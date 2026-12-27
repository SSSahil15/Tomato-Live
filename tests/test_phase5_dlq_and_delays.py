from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from httpx import AsyncClient
import pytest

from app.config import get_settings
from app.models import Order
from app.redis_client import ensure_stream_group
from app.security import create_access_token
from app.worker import _message_retry_key, _process_stream_message, reclaim_stale_messages


@pytest.mark.asyncio
async def test_worker_retry_progression_and_dlq_transition(
    fake_redis, session_factory, monkeypatch
):
    monkeypatch.setenv("WORKER_MAX_RETRIES", "3")
    monkeypatch.setenv("DISPATCH_DLQ_STREAM", "dispatch:p5_dlq")
    get_settings.cache_clear()

    stream = "dispatch:p5_poison"
    group = "dispatch-p5-grp"
    try:
        await ensure_stream_group(fake_redis, stream, group)
        msg_id = await fake_redis.xadd(stream, {"order_id": "ord-poison", "reason": "READY"})
        await fake_redis.xreadgroup(groupname=group, consumername="w1", streams={stream: ">"}, count=1)

        with patch("app.worker.dispatch_order_once", new=AsyncMock(side_effect=RuntimeError("boom-secret-detail"))):
            # Attempt 1 & 2: must stay pending (NOT ACKed, NOT in DLQ)
            for expected_attempt in (1, 2):
                ok = await _process_stream_message(
                    fake_redis, session_factory, stream, group, msg_id, {"order_id": "ord-poison", "reason": "READY"}
                )
                assert ok is False
                assert int(await fake_redis.get(_message_retry_key(stream, msg_id))) == expected_attempt
                assert (await fake_redis.xpending(stream, group))["pending"] == 1
                assert await fake_redis.xlen("dispatch:p5_dlq") == 0

            # Attempt 3: reaches max_retries -> moved to DLQ and THEN ACKed
            ok3 = await _process_stream_message(
                fake_redis, session_factory, stream, group, msg_id, {"order_id": "ord-poison", "reason": "READY"}
            )
            assert ok3 is False

        assert (await fake_redis.xpending(stream, group))["pending"] == 0
        assert await fake_redis.get(_message_retry_key(stream, msg_id)) is None
        dlq_entries = await fake_redis.xrange("dispatch:p5_dlq", "-", "+")
        assert len(dlq_entries) == 1
        _, dlq_fields = dlq_entries[0]
        assert dlq_fields["order_id"] == "ord-poison"
        assert dlq_fields["original_msg_id"] == msg_id
        assert dlq_fields["attempts"] == "3"
        assert dlq_fields["error_type"] == "RuntimeError"
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_worker_never_acks_when_dlq_write_fails(fake_redis, session_factory, monkeypatch):
    monkeypatch.setenv("WORKER_MAX_RETRIES", "1")
    get_settings.cache_clear()
    stream = "dispatch:p5_dlq_fail"
    group = "dispatch-p5-dlq-fail-grp"
    try:
        await ensure_stream_group(fake_redis, stream, group)
        msg_id = await fake_redis.xadd(stream, {"order_id": "ord-no-dlq"})
        await fake_redis.xreadgroup(groupname=group, consumername="w1", streams={stream: ">"}, count=1)

        with patch("app.worker.dispatch_order_once", new=AsyncMock(side_effect=RuntimeError("db fail"))), patch.object(
            fake_redis, "eval", new=AsyncMock(side_effect=RuntimeError("dlq lua write fail"))
        ), patch.object(
            fake_redis, "xadd", new=AsyncMock(side_effect=RuntimeError("dlq write fail"))
        ):
            ok = await _process_stream_message(
                fake_redis, session_factory, stream, group, msg_id, {"order_id": "ord-no-dlq"}
            )
            assert ok is False

        # Message MUST remain pending because DLQ write failed
        assert (await fake_redis.xpending(stream, group))["pending"] == 1
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_worker_restart_recovery_succeeds_before_max_retries(
    fake_redis, session_factory, monkeypatch
):
    monkeypatch.setenv("WORKER_MAX_RETRIES", "3")
    get_settings.cache_clear()
    stream = "dispatch:p5_recover"
    group = "dispatch-p5-rec-grp"
    try:
        await ensure_stream_group(fake_redis, stream, group)
        msg_id = await fake_redis.xadd(stream, {"order_id": "ord-rec"})
        await fake_redis.xreadgroup(groupname=group, consumername="crashed-w", streams={stream: ">"}, count=1)

        # Fail once before "restart"
        with patch("app.worker.dispatch_order_once", new=AsyncMock(side_effect=RuntimeError("transient"))):
            await _process_stream_message(
                fake_redis, session_factory, stream, group, msg_id, {"order_id": "ord-rec"}
            )
        assert int(await fake_redis.get(_message_retry_key(stream, msg_id))) == 1

        # New worker restarts and reclaims pending message -> succeeds & clears retry key
        with patch("app.worker.dispatch_order_once", new=AsyncMock(return_value=None)):
            reclaimed = await reclaim_stale_messages(
                redis=fake_redis,
                session_factory=session_factory,
                stream_name=stream,
                group_name=group,
                consumer_name="new-w",
                min_idle_ms=0,
            )
        assert reclaimed == 1
        assert (await fake_redis.xpending(stream, group))["pending"] == 0
        assert await fake_redis.get(_message_retry_key(stream, msg_id)) is None
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ops_metrics_exposes_dispatch_dlq_length(client: AsyncClient, fake_redis):
    settings = get_settings()
    admin_token = create_access_token(subject="admin-p5", role="admin", email="admin-p5@tomato.test")
    await fake_redis.xadd(settings.dispatch_dlq_stream, {"order_id": "dead-1", "attempts": "5"})

    resp = await client.get(
        "/api/support/ops/metrics",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    assert resp.json()["dispatch_dlq_length"] == 1


@pytest.mark.asyncio
async def test_sql_delay_filter_finds_delayed_order_past_1000_on_track_orders(
    client: AsyncClient, session_factory
):
    admin_token = create_access_token(subject="admin-p5-d", role="admin", email="admin-p5d@tomato.test")
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 0, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
        )
    ).json()
    rest, cust = actors["restaurants"][0], actors["customers"][0]
    now = datetime.now(timezone.utc)

    async with session_factory() as db:
        # Insert 1050 recent ON_TRACK orders that would have pushed past the old 1000 scan limit
        for i in range(1050):
            db.add(
                Order(
                    customer_id=cust["id"],
                    restaurant_id=rest["id"],
                    idempotency_key=f"bulk-ot-{i}",
                    status="PLACED",
                    payment_status="PENDING",
                    items=[{"name": "A", "quantity": 1, "unit_price": "10.00"}],
                    total=Decimal("10.00"),
                    currency="INR",
                    delivery_lat=12.98,
                    delivery_lng=77.60,
                    restaurant_lat=12.97,
                    restaurant_lng=77.59,
                    created_at=now - timedelta(seconds=10),
                )
            )
        # Insert 1 delayed order past payment grace threshold
        delayed_ord = Order(
            customer_id=cust["id"],
            restaurant_id=rest["id"],
            idempotency_key="delayed-past-grace",
            status="PLACED",
            payment_status="PENDING",
            items=[{"name": "B", "quantity": 1, "unit_price": "99.00"}],
            total=Decimal("99.00"),
            currency="INR",
            delivery_lat=12.98,
            delivery_lng=77.60,
            restaurant_lat=12.97,
            restaurant_lng=77.59,
            created_at=now - timedelta(seconds=600),
        )
        db.add(delayed_ord)
        await db.commit()
        delayed_id = delayed_ord.id

    resp = await client.get(
        "/api/support/ops/delays?limit=10",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 1
    assert data["orders"][0]["order_id"] == delayed_id
    assert data["orders"][0]["delay_classification"]["primary_reason"] == "PAYMENT_PENDING"
