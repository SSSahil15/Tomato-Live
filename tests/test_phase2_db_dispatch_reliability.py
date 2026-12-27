import asyncio
from datetime import datetime, timedelta, timezone
import os
from unittest.mock import AsyncMock, patch

from httpx import AsyncClient
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select, update

from app.models import DispatchOffer, Order, OrderEvent, Rider
from app.redis_client import atomic_update_rider_location, rider_last_seen_key, rider_meta_key
from app.security import create_access_token
from app.services.dispatch import dispatch_order_once, reset_waiting_orders_retry_cooldown
from tests.conftest import create_signed_payment


def _is_postgres() -> bool:
    return (os.getenv("TEST_DATABASE_URL") or "").startswith("postgresql")


@pytest.mark.asyncio
async def test_atomic_rider_location_rejects_older_and_tiebreaks_version(fake_redis):
    rider_id = "rider-atomic-1"
    t1 = datetime(2026, 12, 27, 12, 0, 10, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 27, 12, 0, 20, tzinfo=timezone.utc)

    # First write at t2, version 2
    applied = await atomic_update_rider_location(
        fake_redis,
        rider_id=rider_id,
        lat=12.9720,
        lng=77.5950,
        effective_ts=t2.timestamp(),
        effective_iso=t2.isoformat(),
        version=2,
        heading=90.0,
        speed_mps=5.0,
        ttl_seconds=120,
    )
    assert applied is True

    # Older timestamp (t1) with higher version must be rejected
    stale_applied = await atomic_update_rider_location(
        fake_redis,
        rider_id=rider_id,
        lat=12.9000,
        lng=77.5000,
        effective_ts=t1.timestamp(),
        effective_iso=t1.isoformat(),
        version=99,
        heading=180.0,
        speed_mps=1.0,
        ttl_seconds=120,
    )
    assert stale_applied is False

    # Same timestamp (t2) with equal version must be rejected
    dup_applied = await atomic_update_rider_location(
        fake_redis,
        rider_id=rider_id,
        lat=12.9100,
        lng=77.5100,
        effective_ts=t2.timestamp(),
        effective_iso=t2.isoformat(),
        version=2,
        heading=0.0,
        speed_mps=0.0,
        ttl_seconds=120,
    )
    assert dup_applied is False

    # Same timestamp (t2) with higher version (3) must be accepted
    tie_applied = await atomic_update_rider_location(
        fake_redis,
        rider_id=rider_id,
        lat=12.9735,
        lng=77.5965,
        effective_ts=t2.timestamp(),
        effective_iso=t2.isoformat(),
        version=3,
        heading=270.0,
        speed_mps=7.5,
        ttl_seconds=120,
    )
    assert tie_applied is True

    pos = await fake_redis.geopos("riders:geo", rider_id)
    assert pos and pos[0] is not None
    lng, lat = pos[0]
    assert abs(lat - 12.9735) < 0.001
    assert abs(lng - 77.5965) < 0.001
    assert await fake_redis.get(rider_last_seen_key(rider_id)) == t2.isoformat()
    meta = await fake_redis.hgetall(rider_meta_key(rider_id))
    assert meta["version"] == "3"
    assert float(meta["last_seen_ts"]) == t2.timestamp()


@pytest.mark.asyncio
async def test_atomic_rider_location_concurrent_updates_keep_newest(fake_redis):
    rider_id = "rider-atomic-conc"
    base_ts = datetime(2026, 12, 27, 12, 5, 0, tzinfo=timezone.utc).timestamp()

    # Launch out-of-order concurrent updates with distinct (effective_ts, version)
    tasks = [
        atomic_update_rider_location(
            fake_redis,
            rider_id=rider_id,
            lat=12.9700 + i * 0.001,
            lng=77.5900 + i * 0.001,
            effective_ts=base_ts + i,
            effective_iso=datetime.fromtimestamp(base_ts + i, tz=timezone.utc).isoformat(),
            version=i,
            heading=None,
            speed_mps=None,
            ttl_seconds=120,
        )
        for i in [3, 1, 5, 2, 4]
    ]
    await asyncio.gather(*tasks)

    meta = await fake_redis.hgetall(rider_meta_key(rider_id))
    assert float(meta["last_seen_ts"]) == base_ts + 5
    assert meta["version"] == "5"


@pytest.mark.asyncio
async def test_rider_location_redis_outage_preserves_db_commit(
    client: AsyncClient, session_factory
):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 0,
                "customers": 0,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    rider = actors["riders"][0]

    with patch(
        "app.services.locations.atomic_update_rider_location",
        new=AsyncMock(side_effect=RedisConnectionError("redis down")),
    ):
        resp = await client.post(
            f"/api/riders/{rider['id']}/location",
            headers={"Authorization": f"Bearer {rider['token']}"},
            json={"lat": 12.9805, "lng": 77.6015},
        )
    assert resp.status_code == 200

    async with session_factory() as db:
        db_rider = await db.get(Rider, rider["id"])
        assert db_rider is not None
        assert abs(db_rider.last_lat - 12.9805) < 1e-6
        assert abs(db_rider.last_lng - 77.6015) < 1e-6
        assert db_rider.last_location_version >= 1
        assert db_rider.is_online is True


@pytest.mark.asyncio
async def test_dispatch_fallback_empty_redis_geo_selects_eligible_rider(
    client: AsyncClient, session_factory, fake_redis
):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 1,
            },
        )
    ).json()
    r1, r2 = actors["riders"][0], actors["riders"][1]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    # Put both riders online in DB
    await client.post(
        f"/api/riders/{r1['id']}/location",
        headers={"Authorization": f"Bearer {r1['token']}"},
        json={"lat": 12.9717, "lng": 77.5947},
    )
    await client.post(
        f"/api/riders/{r2['id']}/location",
        headers={"Authorization": f"Bearer {r2['token']}"},
        json={"lat": 12.9725, "lng": 77.5955},
    )

    # Clear Redis GEO completely to force DB fallback
    await fake_redis.delete("riders:geo")

    order_ids = []
    for i in range(2):
        o = (
            await client.post(
                "/api/orders",
                headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": f"fb-ord-{i}"},
                json={
                    "restaurant_id": rest["id"],
                    "items": [{"name": "Dosa", "quantity": 1, "unit_price": "100.00"}],
                    "delivery_lat": 12.9800,
                    "delivery_lng": 77.6000,
                },
            )
        ).json()
        await create_signed_payment(client, o["id"], 100.0, event_id=f"evt_fb_{i}")
        await client.post(
            f"/api/orders/{o['id']}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "ACCEPTED"},
        )
        await client.post(
            f"/api/orders/{o['id']}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "READY"},
        )
        order_ids.append(o["id"])

    async with session_factory() as db:
        off1 = await dispatch_order_once(db, fake_redis, order_ids[0])
    async with session_factory() as db:
        off2 = await dispatch_order_once(db, fake_redis, order_ids[1])

    assert off1 is not None and off2 is not None
    # Each rider has capacity=1, so fallback must pick two distinct riders
    assert {off1.rider_id, off2.rider_id} == {r1["id"], r2["id"]}


@pytest.mark.asyncio
async def test_accepted_batch_cancellation_detaches_both_orders_cleanly(
    client: AsyncClient, session_factory, fake_redis
):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 2,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust_a, cust_b = actors["customers"][0], actors["customers"][1]
    admin_token = create_access_token(subject="admin-p2", role="admin", email="admin-p2@tomato.test")

    await client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": 12.9716, "lng": 77.5946},
    )

    ord_a = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust_a['token']}", "Idempotency-Key": "p2-batch-a"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Biryani", "quantity": 1, "unit_price": "300.00"}],
                "delivery_lat": 12.9801,
                "delivery_lng": 77.6001,
            },
        )
    ).json()
    ord_b = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust_b['token']}", "Idempotency-Key": "p2-batch-b"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Raita", "quantity": 1, "unit_price": "50.00"}],
                "delivery_lat": 12.9812,
                "delivery_lng": 77.6012,
            },
        )
    ).json()

    await create_signed_payment(client, ord_a["id"], 300.0, event_id="evt_p2_ba")
    await create_signed_payment(client, ord_b["id"], 50.0, event_id="evt_p2_bb")

    for oid in (ord_a["id"], ord_b["id"]):
        await client.post(
            f"/api/orders/{oid}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "ACCEPTED"},
        )
        await client.post(
            f"/api/orders/{oid}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "READY"},
        )

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, ord_a["id"])
        assert offer is not None and offer.batch_id is not None

    acc = await client.post(
        f"/api/riders/{rider['id']}/offers/{offer.id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert acc.status_code == 200

    # Cancel order A while READY & assigned in an accepted batch
    cancel_res = await client.post(
        f"/api/orders/{ord_a['id']}/status",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"status": "CANCELLED", "reason": "Customer requested cancel"},
    )
    assert cancel_res.status_code == 200

    # Both orders must be detached from batch_id / batch_sequence / batch_route_stops
    async with session_factory() as db:
        db_a = await db.get(Order, ord_a["id"])
        db_b = await db.get(Order, ord_b["id"])
        assert db_a is not None and db_b is not None
        assert db_a.status == "CANCELLED"
        assert db_a.batch_id is None
        assert db_a.batch_sequence is None
        assert db_a.batch_route_stops is None

        # Surviving order B stays READY with the same rider assigned, now solo
        assert db_b.status == "READY"
        assert db_b.assigned_rider_id == rider["id"]
        assert db_b.batch_id is None
        assert db_b.batch_sequence is None
        assert db_b.batch_route_stops is None

        # Rider active_load decremented from 2 -> 1
        db_rider = await db.get(Rider, rider["id"])
        assert db_rider is not None and db_rider.active_load == 1

        # BATCH_ORDER_DETACHED event recorded on surviving order B
        ev_res = await db.execute(
            select(OrderEvent).where(
                OrderEvent.order_id == ord_b["id"],
                OrderEvent.event_type == "BATCH_ORDER_DETACHED",
            )
        )
        assert ev_res.scalar_one_or_none() is not None

    # Customer B's support timeline must still NOT reveal cancelled order A's ID
    sup_res = await client.post(
        "/api/support/ask",
        headers={"Authorization": f"Bearer {cust_b['token']}"},
        json={"question": f"What is the timeline for order {ord_b['id']}?", "order_id": ord_b["id"]},
    )
    assert sup_res.status_code == 200
    assert ord_a["id"] not in sup_res.text


@pytest.mark.asyncio
async def test_legacy_null_idempotency_fingerprint_validates_durable_columns(
    client: AsyncClient, session_factory
):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 0,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 1,
            },
        )
    ).json()
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    base_payload = {
        "restaurant_id": rest["id"],
        "items": [{"name": "Idli", "quantity": 2, "unit_price": "40.00"}],
        "delivery_lat": 12.9800,
        "delivery_lng": 77.6000,
        "delivery_address": "12 MG Road",
        "notes": "No onion",
    }
    first = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "legacy-key-1"},
        json=base_payload,
    )
    assert first.status_code == 201
    order_id = first.json()["id"]

    # Simulate legacy pre-0005 row with NULL idempotency_fingerprint
    async with session_factory() as db:
        await db.execute(
            update(Order).where(Order.id == order_id).values(idempotency_fingerprint=None)
        )
        await db.commit()

    # Exact same payload succeeds idempotently
    same = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "legacy-key-1"},
        json=base_payload,
    )
    assert same.status_code == 200
    assert same.json()["id"] == order_id

    # Modified payload MUST be rejected with 409 IDEMPOTENCY_KEY_REUSED
    diff_payload = {**base_payload, "items": [{"name": "Idli", "quantity": 3, "unit_price": "40.00"}]}
    mismatch = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "legacy-key-1"},
        json=diff_payload,
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


@pytest.mark.skipif(not _is_postgres(), reason="Requires PostgreSQL row-level locking")
@pytest.mark.asyncio
async def test_postgres_concurrent_cancellation_and_retry_cooldown_no_deadlock(
    client: AsyncClient, session_factory, fake_redis
):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 2,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust_a, cust_b = actors["customers"][0], actors["customers"][1]
    admin_token = create_access_token(subject="admin-p2-dl", role="admin", email="admin-p2-dl@tomato.test")

    await client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": 12.9716, "lng": 77.5946},
    )

    ord_a = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust_a['token']}", "Idempotency-Key": "dl-a"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Thali", "quantity": 1, "unit_price": "220.00"}],
                "delivery_lat": 12.9801,
                "delivery_lng": 77.6001,
            },
        )
    ).json()
    ord_b = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust_b['token']}", "Idempotency-Key": "dl-b"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Lassi", "quantity": 1, "unit_price": "80.00"}],
                "delivery_lat": 12.9810,
                "delivery_lng": 77.6010,
            },
        )
    ).json()
    await create_signed_payment(client, ord_a["id"], 220.0, event_id="evt_dl_a")
    await create_signed_payment(client, ord_b["id"], 80.0, event_id="evt_dl_b")
    for oid in (ord_a["id"], ord_b["id"]):
        await client.post(
            f"/api/orders/{oid}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "ACCEPTED"},
        )
        await client.post(
            f"/api/orders/{oid}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "READY"},
        )

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, ord_a["id"])
        assert offer is not None
    await client.post(
        f"/api/riders/{rider['id']}/offers/{offer.id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )

    # Set cooldown on ord_b then run concurrent cancel of ord_a + cooldown reset
    async with session_factory() as db:
        await db.execute(
            update(Order)
            .where(Order.id == ord_b["id"])
            .values(next_dispatch_retry_at=datetime.now(timezone.utc) + timedelta(minutes=2))
        )
        await db.commit()

    async def cancel_a():
        return await client.post(
            f"/api/orders/{ord_a['id']}/status",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"status": "CANCELLED", "reason": "Concurrent test"},
        )

    async def reset_cooldown():
        async with session_factory() as db:
            await reset_waiting_orders_retry_cooldown(db)
            await db.commit()

    res_a, _ = await asyncio.gather(cancel_a(), reset_cooldown())
    assert res_a.status_code == 200
