from unittest.mock import AsyncMock, patch

from httpx import AsyncClient
import pytest

from app.config import get_settings
from app.redis_client import ensure_stream_group
from app.worker import _dlq_seen_key, _message_retry_key, _move_to_dlq, _process_stream_message, reclaim_stale_messages


@pytest.mark.asyncio
async def test_atomic_dlq_deduplicates_repeated_transition_and_excludes_raw_exception(
    fake_redis, monkeypatch
):
    dlq_stream = "dispatch:p6_dlq"
    stream = "dispatch:p6_primary"
    group = "dispatch-p6-grp"
    monkeypatch.setenv("DISPATCH_DLQ_STREAM", dlq_stream)
    get_settings.cache_clear()

    try:
        await ensure_stream_group(fake_redis, stream, group)
        msg_id = await fake_redis.xadd(stream, {"order_id": "ord-p6-dup", "reason": "READY"})
        await fake_redis.xreadgroup(groupname=group, consumername="w1", streams={stream: ">"}, count=1)
        await fake_redis.set(_message_retry_key(stream, msg_id), "5")

        exc = RuntimeError("FATAL postgres://user:SuperSecretPass@db/tomato params={'card': '4111'}")
        first = await _move_to_dlq(
            fake_redis,
            stream_name=stream,
            group_name=group,
            msg_id=msg_id,
            order_id="ord-p6-dup",
            reason="READY",
            attempts=5,
            exc=exc,
        )
        assert first != "DUPLICATE"

        # Simulate crash retry calling _move_to_dlq again for the same original_msg_id
        second = await _move_to_dlq(
            fake_redis,
            stream_name=stream,
            group_name=group,
            msg_id=msg_id,
            order_id="ord-p6-dup",
            reason="READY",
            attempts=6,
            exc=exc,
        )
        assert second == "DUPLICATE"

        # Exactly 1 DLQ entry, original ACKed, retry key deleted, dedup marker set with TTL
        dlq_entries = await fake_redis.xrange(dlq_stream, "-", "+")
        assert len(dlq_entries) == 1
        _, fields = dlq_entries[0]
        assert fields["order_id"] == "ord-p6-dup"
        assert fields["original_msg_id"] == msg_id
        assert fields["error_type"] == "RuntimeError"
        assert fields["error_code"] == "DISPATCH_FAILED_MAX_RETRIES"
        assert "error_message" not in fields
        assert "SuperSecretPass" not in str(fields)
        assert "4111" not in str(fields)

        assert (await fake_redis.xpending(stream, group))["pending"] == 0
        assert await fake_redis.get(_message_retry_key(stream, msg_id)) is None
        assert await fake_redis.ttl(_dlq_seen_key(dlq_stream, msg_id)) > 0
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_atomic_dlq_failure_keeps_message_pending(fake_redis, session_factory, monkeypatch):
    monkeypatch.setenv("WORKER_MAX_RETRIES", "1")
    monkeypatch.setenv("DISPATCH_DLQ_STREAM", "dispatch:p6_dlq_err")
    get_settings.cache_clear()
    stream = "dispatch:p6_err"
    group = "dispatch-p6-err-grp"

    try:
        await ensure_stream_group(fake_redis, stream, group)
        msg_id = await fake_redis.xadd(stream, {"order_id": "ord-dlq-err"})
        await fake_redis.xreadgroup(groupname=group, consumername="w1", streams={stream: ">"}, count=1)

        with patch("app.worker.dispatch_order_once", new=AsyncMock(side_effect=RuntimeError("db down"))), patch(
            "app.worker._move_to_dlq", new=AsyncMock(side_effect=RuntimeError("redis eval fail"))
        ):
            ok = await _process_stream_message(
                fake_redis, session_factory, stream, group, msg_id, {"order_id": "ord-dlq-err"}
            )
        assert ok is False
        assert (await fake_redis.xpending(stream, group))["pending"] == 1
        assert await fake_redis.xlen("dispatch:p6_dlq_err") == 0
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_reclaim_stale_messages_respects_max_total_budget(fake_redis, session_factory):
    stream = "dispatch:p6_budget"
    group = "dispatch-p6-budget-grp"
    await ensure_stream_group(fake_redis, stream, group)
    for i in range(5):
        await fake_redis.xadd(stream, {"order_id": f"ord-b-{i}"})
    await fake_redis.xreadgroup(groupname=group, consumername="dead-w", streams={stream: ">"}, count=5)

    with patch("app.worker.dispatch_order_once", new=AsyncMock(return_value=None)):
        reclaimed = await reclaim_stale_messages(
            redis=fake_redis,
            session_factory=session_factory,
            stream_name=stream,
            group_name=group,
            consumer_name="live-w",
            min_idle_ms=0,
            count=20,
            max_total=2,
        )
    assert reclaimed == 2
    assert (await fake_redis.xpending(stream, group))["pending"] == 3


@pytest.mark.asyncio
async def test_sse_rejects_query_param_token_and_requires_bearer_header(client: AsyncClient):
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
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "p6-sse-auth"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Coffee", "quantity": 1, "unit_price": "50.00"}],
                "delivery_lat": 12.98,
                "delivery_lng": 77.60,
            },
        )
    ).json()

    # Legacy ?token= query param MUST be rejected with 401
    q_resp = await client.get(f"/api/orders/{order['id']}/track?token={cust['token']}")
    assert q_resp.status_code == 401
    assert q_resp.json()["error"]["code"] == "UNAUTHORIZED"

    # Missing auth entirely returns 401
    none_resp = await client.get(f"/api/orders/{order['id']}/track")
    assert none_resp.status_code == 401
