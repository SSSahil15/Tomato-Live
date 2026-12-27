import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from httpx import AsyncClient
import pytest

from app.config import get_settings
from app.models import Order, OutboxEvent
from app.redis_client import ensure_stream_group
from app.security import Actor, create_access_token
from app.services.tracking import stream_order_tracking
from app.worker import _process_stream_message, reclaim_stale_messages, run_stream_consumer


@pytest.mark.asyncio
async def test_worker_bounded_concurrency_backpressure_and_graceful_shutdown(
    fake_redis, session_factory, monkeypatch
):
    monkeypatch.setenv("WORKER_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("WORKER_QUEUE_MAXSIZE", "3")
    monkeypatch.setenv("WORKER_SHUTDOWN_TIMEOUT_SECONDS", "5.0")
    monkeypatch.setenv("DISPATCH_STREAM", "dispatch:p4_test")
    monkeypatch.setenv("DISPATCH_GROUP", "dispatch-p4-grp")
    get_settings.cache_clear()

    active = 0
    max_active = 0
    processed: list[str] = []
    started_two = asyncio.Event()
    release = asyncio.Event()

    async def fake_process(redis, sf, stream_name, group_name, msg_id, fields):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        if active >= 2:
            started_two.set()
        await release.wait()
        processed.append(str(fields["order_id"]))
        active -= 1
        await redis.xack(stream_name, group_name, msg_id)
        return True

    try:
        await ensure_stream_group(fake_redis, "dispatch:p4_test", "dispatch-p4-grp")
        for i in range(6):
            await fake_redis.xadd("dispatch:p4_test", {"order_id": f"ord-{i}", "reason": "READY"})

        stop_event = asyncio.Event()
        with patch("app.worker.get_redis", return_value=fake_redis), patch(
            "app.worker.get_session_factory", return_value=session_factory
        ), patch("app.worker._process_stream_message", side_effect=fake_process):
            consumer_task = asyncio.create_task(run_stream_consumer(stop_event, "worker-p4-1"))
            await asyncio.wait_for(started_two.wait(), timeout=3.0)
            # While workers are blocked, active count must NEVER exceed WORKER_MAX_CONCURRENCY=2
            await asyncio.sleep(0.15)
            assert max_active <= 2

            # Signal graceful shutdown and release in-flight work
            stop_event.set()
            release.set()
            await asyncio.wait_for(consumer_task, timeout=5.0)

        assert max_active == 2
        assert len(processed) >= 2
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_failed_message_not_acked_and_remains_recoverable(fake_redis, session_factory):
    stream = "dispatch:p4_fail"
    group = "dispatch-p4-fail-grp"
    await ensure_stream_group(fake_redis, stream, group)
    msg_id = await fake_redis.xadd(stream, {"order_id": "ord-fail-1", "reason": "READY"})
    await fake_redis.xreadgroup(groupname=group, consumername="c-dead", streams={stream: ">"}, count=1)

    # First attempt fails: must return False and NOT acknowledge the message
    with patch("app.worker.dispatch_order_once", new=AsyncMock(side_effect=RuntimeError("db blip"))):
        ok = await _process_stream_message(
            fake_redis, session_factory, stream, group, msg_id, {"order_id": "ord-fail-1"}
        )
    assert ok is False
    pend = await fake_redis.xpending(stream, group)
    assert pend["pending"] == 1

    # Second attempt succeeds via XAUTOCLAIM recovery and acknowledges message
    with patch("app.worker.dispatch_order_once", new=AsyncMock(return_value=None)):
        reclaimed = await reclaim_stale_messages(
            redis=fake_redis,
            session_factory=session_factory,
            stream_name=stream,
            group_name=group,
            consumer_name="c-alive",
            min_idle_ms=0,
        )
    assert reclaimed == 1
    pend_after = await fake_redis.xpending(stream, group)
    assert pend_after["pending"] == 0


@pytest.mark.asyncio
async def test_sse_disconnect_releases_pubsub_and_emits_keepalive(
    client: AsyncClient, session_factory, fake_redis, monkeypatch
):
    monkeypatch.setenv("SSE_KEEPALIVE_SECONDS", "1")
    get_settings.cache_clear()
    try:
        actors = (
            await client.post(
                "/api/eval/actors",
                json={
                    "riders": 0,
                    "restaurants": 1,
                    "customers": 1,
                    "near": {"lat": 12.97, "lng": 77.59},
                },
            )
        ).json()
        rest, cust = actors["restaurants"][0], actors["customers"][0]
        order = (
            await client.post(
                "/api/orders",
                headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "sse-p4-1"},
                json={
                    "restaurant_id": rest["id"],
                    "items": [{"name": "Tea", "quantity": 1, "unit_price": "20.00"}],
                    "delivery_lat": 12.98,
                    "delivery_lng": 77.60,
                },
            )
        ).json()

        actor = Actor(id=cust["id"], role="customer", email="c@tomato.test")
        unsubscribed = False
        closed = False
        orig_pubsub = fake_redis.pubsub

        def tracked_pubsub(*args, **kwargs):
            ps = orig_pubsub(*args, **kwargs)
            orig_unsub = ps.unsubscribe
            orig_close = ps.aclose

            async def _unsub(*a, **kw):
                nonlocal unsubscribed
                unsubscribed = True
                return await orig_unsub(*a, **kw)

            async def _close(*a, **kw):
                nonlocal closed
                closed = True
                return await orig_close(*a, **kw)

            ps.unsubscribe = _unsub
            ps.aclose = _close
            return ps

        with patch.object(fake_redis, "pubsub", side_effect=tracked_pubsub):
            async with session_factory() as db:
                gen = stream_order_tracking(db, fake_redis, actor, order["id"])
                first = await anext(gen)
                assert first.startswith("event: snapshot")
                keepalive = await asyncio.wait_for(anext(gen), timeout=3.0)
                assert keepalive == ": keepalive\n\n"
                await gen.aclose()

        assert unsubscribed is True
        assert closed is True
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ops_metrics_stream_pending_lag_stale_processing_outbox_and_support_engine(
    client: AsyncClient, session_factory, fake_redis
):
    settings = get_settings()
    admin_token = create_access_token(subject="admin-p4-m", role="admin", email="admin-p4@tomato.test")

    await ensure_stream_group(fake_redis, settings.dispatch_stream, settings.dispatch_group)
    # Add 2 messages, read 1 without ACK -> stream_length=2, pending=1
    await fake_redis.xadd(settings.dispatch_stream, {"order_id": "m1"})
    await fake_redis.xadd(settings.dispatch_stream, {"order_id": "m2"})
    await fake_redis.xreadgroup(
        groupname=settings.dispatch_group,
        consumername="worker-m",
        streams={settings.dispatch_stream: ">"},
        count=1,
    )

    # Insert a stale PROCESSING outbox event older than claim timeout
    stale_ts = datetime.now(timezone.utc) - timedelta(seconds=settings.outbox_claim_timeout_seconds + 30)
    async with session_factory() as db:
        db.add(
            OutboxEvent(
                event_type="dispatch_ready",
                target_kind="stream",
                target_name=settings.dispatch_stream,
                payload={"order_id": "stale-1"},
                status="PROCESSING",
                attempts=1,
                locked_at=stale_ts,
                locked_by="crashed-worker",
            )
        )
        await db.commit()

    resp = await client.get(
        "/api/support/ops/metrics",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    body = resp.json()

    assert body["dispatch_stream_length"] == 2
    assert body["dispatch_stream_pending"] == 1
    assert "dispatch_stream_lag" in body
    assert body["support_engine"] == "deterministic_rules"
    assert body["stale_processing_outbox_count"] == 1
    assert body["oldest_processing_outbox_age_seconds"] >= settings.outbox_claim_timeout_seconds + 20


@pytest.mark.asyncio
async def test_delay_monitoring_catches_newer_payment_failed_behind_older_on_track_orders(
    client: AsyncClient, session_factory
):
    admin_token = create_access_token(subject="admin-p4-d", role="admin", email="admin-p4d@tomato.test")
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 0,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.97, "lng": 77.59},
            },
        )
    ).json()
    rest, cust = actors["restaurants"][0], actors["customers"][0]
    now = datetime.now(timezone.utc)

    async with session_factory() as db:
        # 5 older ON_TRACK orders (within grace window)
        for i in range(5):
            db.add(
                Order(
                    customer_id=cust["id"],
                    restaurant_id=rest["id"],
                    idempotency_key=f"on-track-{i}",
                    status="PLACED",
                    payment_status="PENDING",
                    items=[{"name": "A", "quantity": 1, "unit_price": "10.00"}],
                    total=Decimal("10.00"),
                    currency="INR",
                    delivery_lat=12.98,
                    delivery_lng=77.60,
                    restaurant_lat=12.97,
                    restaurant_lng=77.59,
                    created_at=now - timedelta(seconds=30 + i),
                )
            )
        # 1 newer order with PAYMENT_FAILED
        failed_ord = Order(
            customer_id=cust["id"],
            restaurant_id=rest["id"],
            idempotency_key="failed-newer",
            status="PLACED",
            payment_status="FAILED",
            items=[{"name": "B", "quantity": 1, "unit_price": "50.00"}],
            total=Decimal("50.00"),
            currency="INR",
            delivery_lat=12.98,
            delivery_lng=77.60,
            restaurant_lat=12.97,
            restaurant_lng=77.59,
            created_at=now - timedelta(seconds=5),
        )
        db.add(failed_ord)
        await db.commit()
        failed_id = failed_ord.id

    # Request limit=1: must still surface the newer PAYMENT_FAILED order!
    resp = await client.get(
        "/api/support/ops/delays?limit=1",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 1
    assert data["orders"][0]["order_id"] == failed_id
    assert data["orders"][0]["delay_classification"]["primary_reason"] == "PAYMENT_FAILED"
