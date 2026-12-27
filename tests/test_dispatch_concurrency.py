import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.models import DispatchOffer, Order, Rider
from app.services.dispatch import dispatch_order_once, sweep_expired_offers, sweep_offline_riders
from tests.conftest import create_signed_payment


async def _create_ready_order(client: AsyncClient, customer_token: str, restaurant_id: str, restaurant_token: str, key: str):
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

    # Worker offers order to nearest rider
    async with session_factory() as db:
        offer1 = await dispatch_order_once(db, fake_redis, order["id"])
        assert offer1 is not None
        first_rider = r1 if offer1.rider_id == r1["id"] else r2
        second_rider = r2 if first_rider["id"] == r1["id"] else r1

    # Verify GET /api/riders/{id}/offers returns exact required format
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

    # Second rider accepts successfully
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

    # Seed two competing PENDING offers for the same order
    exp = datetime.now(timezone.utc) + timedelta(seconds=30)
    async with session_factory() as db:
        o1 = DispatchOffer(order_id=order["id"], rider_id=r1["id"], status="PENDING", expires_at=exp)
        o2 = DispatchOffer(order_id=order["id"], rider_id=r2["id"], status="PENDING", expires_at=exp)
        db.add_all([o1, o2])
        await db.commit()
        await db.refresh(o1)
        await db.refresh(o2)

    # Fire both accepts concurrently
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

    statuses = sorted([res1.status_code, res2.status_code])
    assert statuses == [200, 409], f"Expected [200, 409] under concurrent accept race, got {statuses}"

    # Verify DB invariants: exactly one ACCEPTED offer and one assigned rider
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

    # Mark rider silent for 90 seconds
    async with session_factory() as db:
        r_row = await db.get(Rider, rider["id"])
        r_row.last_seen_at = datetime.now(timezone.utc) - timedelta(seconds=90)
        await db.commit()
        await fake_redis.hset(f"riders:meta:{rider['id']}", "last_seen_ts", str((datetime.now(timezone.utc) - timedelta(seconds=90)).timestamp()))

    async with session_factory() as db:
        swept = await sweep_offline_riders(db, fake_redis)
        assert swept == 1

    order = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "offline-order-1")
    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, order["id"])
        assert offer is None
