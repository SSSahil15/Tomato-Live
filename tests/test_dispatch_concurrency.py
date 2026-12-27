import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.config import get_settings
from app.models import DispatchOffer, Order, Rider
from app.services.dispatch import (
    dispatch_order_once,
    retry_unassigned_ready_orders,
    sweep_expired_offers,
    sweep_offline_riders,
)
from tests.conftest import create_signed_payment


async def _create_ready_order(
    client: AsyncClient, customer_token: str, restaurant_id: str, restaurant_token: str, key: str
):
    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {customer_token}", "Idempotency-Key": key},
            json={
                "restaurant_id": restaurant_id,
                "items": [{"name": "Biryani", "quantity": 1, "unit_price": 300.0}],
                "delivery_lat": 12.9850,
                "delivery_lng": 77.6050,
            },
        )
    ).json()
    await create_signed_payment(client, order["id"], 300.0, event_id=f"evt_{key}")
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"status": "ACCEPTED"},
    )
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"status": "READY"},
    )
    return order


@pytest.mark.asyncio
async def test_dispatch_offer_expiry_moves_to_next_rider_and_late_accept_returns_409(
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
    r1, r2 = actors["riders"]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    order = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "exp-order-1")

    async with session_factory() as db:
        offer1 = await dispatch_order_once(db, fake_redis, order["id"])
        assert offer1 is not None
        first_rider = r1 if offer1.rider_id == r1["id"] else r2
        second_rider = r2 if first_rider["id"] == r1["id"] else r1

    offers_resp = await client.get(
        f"/api/riders/{first_rider['id']}/offers",
        headers={"Authorization": f"Bearer {first_rider['token']}"},
    )
    assert offers_resp.status_code == 200
    assert offers_resp.json()["offers"][0]["offer_id"] == offer1.id
    assert offers_resp.json()["offers"][0]["order_id"] == order["id"]

    # Force offer1 expiration
    async with session_factory() as db:
        o = await db.get(DispatchOffer, offer1.id)
        o.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        await db.commit()

    # Late accept MUST return 409 Conflict and NOT assign order
    late_res = await client.post(
        f"/api/riders/{first_rider['id']}/offers/{offer1.id}/accept",
        headers={"Authorization": f"Bearer {first_rider['token']}"},
    )
    assert late_res.status_code == 409
    assert late_res.json()["error"]["code"] == "OFFER_EXPIRED"

    # Worker sweeps & dispatches to the SECOND rider
    async with session_factory() as db:
        await sweep_expired_offers(db, fake_redis)
        offer2 = await dispatch_order_once(db, fake_redis, order["id"])
        assert offer2 is not None
        assert offer2.rider_id == second_rider["id"]

    ok_res = await client.post(
        f"/api/riders/{second_rider['id']}/offers/{offer2.id}/accept",
        headers={"Authorization": f"Bearer {second_rider['token']}"},
    )
    assert ok_res.status_code == 200
    assert ok_res.json()["rider_id"] == second_rider["id"]


@pytest.mark.asyncio
async def test_concurrent_accept_never_double_assigns_order(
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
                "rider_capacity": 2,
            },
        )
    ).json()
    r1, r2 = actors["riders"]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    order = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "race-order-1")

    exp = datetime.now(timezone.utc) + timedelta(seconds=30)
    async with session_factory() as db:
        o1 = DispatchOffer(order_id=order["id"], rider_id=r1["id"], status="PENDING", expires_at=exp)
        o2 = DispatchOffer(order_id=order["id"], rider_id=r2["id"], status="PENDING", expires_at=exp)
        db.add_all([o1, o2])
        await db.commit()
        await db.refresh(o1)
        await db.refresh(o2)

    res1, res2 = await asyncio.gather(
        client.post(
            f"/api/riders/{r1['id']}/offers/{o1.id}/accept",
            headers={"Authorization": f"Bearer {r1['token']}"},
        ),
        client.post(
            f"/api/riders/{r2['id']}/offers/{o2.id}/accept",
            headers={"Authorization": f"Bearer {r2['token']}"},
        ),
    )

    assert sorted([res1.status_code, res2.status_code]) == [200, 409]

    async with session_factory() as db:
        accepted = (
            await db.execute(
                select(DispatchOffer).where(
                    DispatchOffer.order_id == order["id"],
                    DispatchOffer.status == "ACCEPTED",
                )
            )
        ).scalars().all()
        assert len(accepted) == 1
        ord_row = await db.get(Order, order["id"])
        assert ord_row.assigned_rider_id == accepted[0].rider_id


@pytest.mark.asyncio
async def test_rider_capacity_never_exceeded(client: AsyncClient, session_factory, fake_redis):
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

    ord1 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "cap-order-1")
    ord2 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "cap-order-2")

    exp = datetime.now(timezone.utc) + timedelta(seconds=30)
    async with session_factory() as db:
        o1 = DispatchOffer(order_id=ord1["id"], rider_id=rider["id"], status="PENDING", expires_at=exp)
        o2 = DispatchOffer(order_id=ord2["id"], rider_id=rider["id"], status="PENDING", expires_at=exp)
        db.add_all([o1, o2])
        await db.commit()
        await db.refresh(o1)
        await db.refresh(o2)

    res1, res2 = await asyncio.gather(
        client.post(
            f"/api/riders/{rider['id']}/offers/{o1.id}/accept",
            headers={"Authorization": f"Bearer {rider['token']}"},
        ),
        client.post(
            f"/api/riders/{rider['id']}/offers/{o2.id}/accept",
            headers={"Authorization": f"Bearer {rider['token']}"},
        ),
    )

    assert sorted([res1.status_code, res2.status_code]) == [200, 409]
    async with session_factory() as db:
        r_row = await db.get(Rider, rider["id"])
        assert r_row.active_load == 1
        assert r_row.active_load <= r_row.capacity


@pytest.mark.asyncio
async def test_offline_rider_excluded_after_60s(client: AsyncClient, session_factory, fake_redis):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    async with session_factory() as db:
        r_row = await db.get(Rider, rider["id"])
        r_row.last_seen_at = datetime.now(timezone.utc) - timedelta(seconds=90)
        await db.commit()
        await fake_redis.hset(
            f"riders:meta:{rider['id']}",
            "last_seen_ts",
            str((datetime.now(timezone.utc) - timedelta(seconds=90)).timestamp()),
        )

    async with session_factory() as db:
        swept = await sweep_offline_riders(db, fake_redis)
        assert swept == 1

    order = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "offline-order-1")
    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, order["id"])
        assert offer is None


@pytest.mark.asyncio
async def test_pending_offers_reserve_capacity_and_never_exceed_rider_capacity(
    client: AsyncClient, session_factory, fake_redis
):
    """Covers:
    - Multiple orders competing for a rider with capacity 2.
    - Pending offers reserving capacity.
    - A rider never receiving more outstanding offers than their available capacity.
    """
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    orders = [
        await _create_ready_order(client, cust["token"], rest["id"], rest["token"], f"res-ord-{i}")
        for i in range(4)
    ]

    async with session_factory() as db:
        offer1 = await dispatch_order_once(db, fake_redis, orders[0]["id"])
        offer2 = await dispatch_order_once(db, fake_redis, orders[1]["id"])
        # Rider capacity=2 is now fully reserved by 2 unexpired PENDING offers
        offer3 = await dispatch_order_once(db, fake_redis, orders[2]["id"])
        offer4 = await dispatch_order_once(db, fake_redis, orders[3]["id"])

    assert offer1 is not None and offer1.rider_id == rider["id"]
    assert offer2 is not None and offer2.rider_id == rider["id"]
    assert offer3 is None
    assert offer4 is None

    async with session_factory() as db:
        pending_count = (
            await db.execute(
                select(func.count(DispatchOffer.id)).where(
                    DispatchOffer.rider_id == rider["id"],
                    DispatchOffer.status == "PENDING",
                )
            )
        ).scalar_one()
        assert pending_count == 2


@pytest.mark.asyncio
async def test_distribution_to_next_nearest_eligible_rider_when_nearest_reserved(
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
    r1, r2 = actors["riders"]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    # Place r1 right next to restaurant, r2 slightly farther (both within 5km)
    await client.post(
        f"/api/riders/{r1['id']}/location",
        headers={"Authorization": f"Bearer {r1['token']}"},
        json={"lat": 12.9716, "lng": 77.5946},
    )
    await client.post(
        f"/api/riders/{r2['id']}/location",
        headers={"Authorization": f"Bearer {r2['token']}"},
        json={"lat": 12.9760, "lng": 77.5990},
    )

    ord1 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "dist-ord-1")
    ord2 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "dist-ord-2")
    ord3 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "dist-ord-3")

    async with session_factory() as db:
        o1 = await dispatch_order_once(db, fake_redis, ord1["id"])
        o2 = await dispatch_order_once(db, fake_redis, ord2["id"])
        o3 = await dispatch_order_once(db, fake_redis, ord3["id"])

    assert o1 is not None and o1.rider_id == r1["id"]
    assert o2 is not None and o2.rider_id == r2["id"]
    assert o3 is None


@pytest.mark.asyncio
async def test_concurrent_dispatch_attempts_for_last_slot_only_reserve_once(
    client: AsyncClient, db_engine, session_factory, fake_redis
):
    if db_engine.dialect.name != "postgresql":
        pytest.skip("Requires PostgreSQL row-level SELECT ... FOR UPDATE locking")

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

    ord1 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "conc-disp-1")
    ord2 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "conc-disp-2")

    async def run_dispatch(order_id: str):
        async with session_factory() as db:
            return await dispatch_order_once(db, fake_redis, order_id)

    res1, res2 = await asyncio.gather(run_dispatch(ord1["id"]), run_dispatch(ord2["id"]))
    created_offers = [o for o in (res1, res2) if o is not None]

    # On PostgreSQL (row locking), strictly 1 offer is created.
    assert len(created_offers) == 1, f"Expected exactly 1 offer for capacity=1, got {len(created_offers)}"
    assert created_offers[0].rider_id == rider["id"]


@pytest.mark.asyncio
async def test_declined_and_expired_offers_release_reservations(
    client: AsyncClient, session_factory, fake_redis
):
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

    ord1 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "rel-ord-1")
    ord2 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "rel-ord-2")
    ord3 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "rel-ord-3")

    # 1. Offer ord1 to rider -> reserves the only slot
    async with session_factory() as db:
        offer1 = await dispatch_order_once(db, fake_redis, ord1["id"])
        assert offer1 is not None
        assert await dispatch_order_once(db, fake_redis, ord2["id"]) is None

    # 2. Rider declines ord1 -> releases reservation -> ord2 can now be offered
    dec = await client.post(
        f"/api/riders/{rider['id']}/offers/{offer1.id}/decline",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert dec.status_code == 200

    async with session_factory() as db:
        offer2 = await dispatch_order_once(db, fake_redis, ord2["id"])
        assert offer2 is not None
        assert offer2.rider_id == rider["id"]
        assert await dispatch_order_once(db, fake_redis, ord3["id"]) is None

        # 3. Expire offer2 -> sweep -> releases reservation -> ord3 can now be offered
        o2_row = await db.get(DispatchOffer, offer2.id)
        o2_row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        await db.commit()
        await sweep_expired_offers(db, fake_redis)

        offer3 = await dispatch_order_once(db, fake_redis, ord3["id"])
        assert offer3 is not None
        assert offer3.rider_id == rider["id"]


@pytest.mark.asyncio
async def test_retry_cooldown_prevents_repeated_enqueueing_and_resets_when_rider_available(
    client: AsyncClient, session_factory, fake_redis
):
    settings = get_settings()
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

    ord1 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "retry-ord-1")
    ord2 = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "retry-ord-2")

    # Fill the single rider slot with ord1 and accept it
    async with session_factory() as db:
        o1 = await dispatch_order_once(db, fake_redis, ord1["id"])
        assert o1 is not None
    acc = await client.post(
        f"/api/riders/{rider['id']}/offers/{o1.id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert acc.status_code == 200

    # Clear stream to count retry pushes accurately
    await fake_redis.delete(settings.dispatch_stream)

    # Dispatch ord2 -> no eligible rider -> sets persistent cooldown
    async with session_factory() as db:
        o2 = await dispatch_order_once(db, fake_redis, ord2["id"])
        assert o2 is None
        ord2_row = await db.get(Order, ord2["id"])
        assert ord2_row.dispatch_retry_count == 1
        assert ord2_row.next_dispatch_retry_at is not None

        # Calling retry_unassigned_ready_orders during cooldown MUST enqueue 0 items
        assert await retry_unassigned_ready_orders(db, fake_redis) == 0
        assert await retry_unassigned_ready_orders(db, fake_redis) == 0

    assert await fake_redis.xlen(settings.dispatch_stream) == 0

    # Complete ord1 (PICKED_UP -> DELIVERED), freeing rider capacity -> resets cooldown!
    await client.post(
        f"/api/orders/{ord1['id']}/status",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"status": "PICKED_UP"},
    )
    await client.post(
        f"/api/orders/{ord1['id']}/status",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"status": "DELIVERED"},
    )

    # Drain earlier outbox events so we isolate the RETRY requeue strictly
    from app.services.outbox import publish_pending_outbox_events

    async with session_factory() as db:
        await publish_pending_outbox_events(db, fake_redis, publisher_id="test-drain")
    before_stream_len = await fake_redis.xlen(settings.dispatch_stream)

    # Now retry_unassigned_ready_orders SHOULD immediately stage ord2 once via outbox (lease prevents double push)
    async with session_factory() as db:
        assert await retry_unassigned_ready_orders(db, fake_redis) == 1
        assert await retry_unassigned_ready_orders(db, fake_redis) == 0
        # Stream stays unchanged until the transactional outbox publisher delivers it
        assert await fake_redis.xlen(settings.dispatch_stream) == before_stream_len
        assert await publish_pending_outbox_events(db, fake_redis, publisher_id="test-pub") == 1
        o2_after = await dispatch_order_once(db, fake_redis, ord2["id"])
        assert o2_after is not None
        assert o2_after.rider_id == rider["id"]

    assert await fake_redis.xlen(settings.dispatch_stream) == before_stream_len + 1
