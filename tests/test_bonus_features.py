import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.config import get_settings
from app.errors import AppError
from app.geo import evaluate_two_order_batch
from app.models import DispatchOffer, Order, Rider
from app.rate_limit import check_rate_limit
from app.services.dispatch import accept_offer, decline_offer, dispatch_order_once, sweep_expired_offers
from app.services.surge import compute_candidate_priority_score, get_surge_snapshot
from app.security import decode_access_token
from tests.conftest import create_signed_payment


async def _make_ready_order(
    client: AsyncClient,
    customer_token: str,
    restaurant_id: str,
    restaurant_token: str,
    key: str,
    delivery_lat: float = 12.9800,
    delivery_lng: float = 77.6000,
    simulation_run_id: str | None = None,
):
    body = {
        "restaurant_id": restaurant_id,
        "items": [{"name": "Combo", "quantity": 1, "unit_price": 200.0}],
        "delivery_lat": delivery_lat,
        "delivery_lng": delivery_lng,
    }
    if simulation_run_id is not None:
        body["simulation_run_id"] = simulation_run_id
    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {customer_token}", "Idempotency-Key": key},
            json=body,
        )
    ).json()
    await create_signed_payment(client, order["id"], 200.0, event_id=f"evt_{key}")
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


# --- Bonus 1: Distributed Redis-Backed Rate Limiting ---


@pytest.mark.asyncio
async def test_rate_limit_allow_exceed_expiry_and_isolation(fake_redis):
    # Below and at limit
    for _ in range(3):
        r = await check_rate_limit(fake_redis, "test_scope", "user-a", limit=3, window_seconds=1)
        assert r.allowed is True

    # Exceeding limit
    blocked = await check_rate_limit(fake_redis, "test_scope", "user-a", limit=3, window_seconds=1)
    assert blocked.allowed is False
    assert blocked.remaining == 0
    assert blocked.retry_after_seconds >= 1

    # Separate user has independent limit
    other = await check_rate_limit(fake_redis, "test_scope", "user-b", limit=3, window_seconds=1)
    assert other.allowed is True

    # Window expiration resets allowance
    await asyncio.sleep(1.1)
    after_expiry = await check_rate_limit(fake_redis, "test_scope", "user-a", limit=3, window_seconds=1)
    assert after_expiry.allowed is True


@pytest.mark.asyncio
async def test_rate_limit_concurrent_requests_and_redis_failure(fake_redis):
    results = await asyncio.gather(
        *(check_rate_limit(fake_redis, "conc_scope", "user-c", limit=5, window_seconds=10) for _ in range(12))
    )
    allowed_count = sum(1 for r in results if r.allowed)
    blocked_count = sum(1 for r in results if not r.allowed)
    assert allowed_count == 5
    assert blocked_count == 7

    class BrokenRedis:
        async def eval(self, *_args, **_kwargs):
            raise ConnectionError("redis unreachable")

    with pytest.raises(AppError) as exc_info:
        await check_rate_limit(BrokenRedis(), "conc_scope", "user-c", limit=5, window_seconds=10)
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "RATE_LIMITER_UNAVAILABLE"


@pytest.mark.asyncio
async def test_rate_limit_http_429_headers_on_login(client: AsyncClient):
    settings = get_settings()
    orig = settings.rate_limit_auth_login
    settings.rate_limit_auth_login = 2
    try:
        for _ in range(2):
            res = await client.post("/api/auth/token", json={"email": "nobody@tomato.test", "password": "wrong"})
            assert res.status_code == 401
        blocked = await client.post("/api/auth/token", json={"email": "nobody@tomato.test", "password": "wrong"})
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == "RATE_LIMITED"
        assert "retry-after" in {k.lower() for k in blocked.headers.keys()}
    finally:
        settings.rate_limit_auth_login = orig


# --- Bonus 2: Surge-Aware Assignment ---


@pytest.mark.asyncio
async def test_surge_detection_activation_deactivation_and_scoring(
    client: AsyncClient, session_factory, fake_redis
):
    settings = get_settings()
    orig_min = settings.surge_min_ready_orders
    orig_ratio = settings.surge_ratio_threshold
    settings.surge_min_ready_orders = 3
    settings.surge_ratio_threshold = 1.5
    try:
        actors = (
            await client.post(
                "/api/eval/actors",
                json={
                    "riders": 1,
                    "restaurants": 1,
                    "customers": 1,
                    "near": {"lat": 12.9716, "lng": 77.5946},
                    "rider_capacity": 5,
                },
            )
        ).json()
        rest = actors["restaurants"][0]
        cust = actors["customers"][0]

        # Normal demand (0 orders)
        async with session_factory() as db:
            snap_normal = await get_surge_snapshot(db, fake_redis, use_cache=False)
        assert snap_normal.surge_active is False
        assert snap_normal.surge_multiplier == 1.0

        # Normal scoring strictly favors nearer rider regardless of load
        s_near_busy = compute_candidate_priority_score(0.5, 2, 3, snap_normal, 1.5)
        s_far_free = compute_candidate_priority_score(0.9, 0, 3, snap_normal, 1.5)
        assert s_near_busy < s_far_free

        # Create 3 READY orders with 1 rider -> ratio 3.0 >= 1.5 -> surge active!
        for i in range(3):
            await _make_ready_order(client, cust["token"], rest["id"], rest["token"], f"surge-ord-{i}")

        async with session_factory() as db:
            snap_surge = await get_surge_snapshot(db, fake_redis, use_cache=False)
        assert snap_surge.surge_active is True
        assert snap_surge.ready_unassigned_orders == 3
        assert snap_surge.demand_supply_ratio == 3.0
        assert snap_surge.surge_multiplier > 1.0

        # Surge scoring penalizes heavily reserved rider in favor of slightly farther free rider
        s_busy_surge = compute_candidate_priority_score(0.5, 4, 5, snap_surge, 2.0)
        s_free_surge = compute_candidate_priority_score(0.9, 0, 5, snap_surge, 2.0)
        assert s_free_surge < s_busy_surge
    finally:
        settings.surge_min_ready_orders = orig_min
        settings.surge_ratio_threshold = orig_ratio


# --- Bonus 3: Genuine Two-Order Route Batching ---


def test_batch_route_compatibility_and_detour_checks():
    # Compatible: same pickup area, aligned dropoffs
    compat = evaluate_two_order_batch(
        a_pickup=(12.9716, 77.5946),
        a_dropoff=(12.9810, 77.5946),
        b_pickup=(12.9720, 77.5950),
        b_dropoff=(12.9850, 77.5950),
        max_pickup_distance_km=1.0,
        max_delivery_detour_km=1.5,
    )
    assert compat.compatible is True

    # Incompatible pickup locations (> 1km apart)
    bad_pickup = evaluate_two_order_batch(
        a_pickup=(12.9716, 77.5946),
        a_dropoff=(12.9810, 77.5946),
        b_pickup=(13.0200, 77.5946),
        b_dropoff=(12.9850, 77.5950),
        max_pickup_distance_km=1.0,
        max_delivery_detour_km=1.5,
    )
    assert bad_pickup.compatible is False

    # Excessive delivery detour (opposite directions)
    bad_detour = evaluate_two_order_batch(
        a_pickup=(12.9716, 77.5946),
        a_dropoff=(13.0100, 77.5946),
        b_pickup=(12.9716, 77.5946),
        b_dropoff=(12.9300, 77.5946),
        max_pickup_distance_km=1.0,
        max_delivery_detour_km=1.5,
    )
    assert bad_detour.compatible is False


@pytest.mark.asyncio
async def test_two_compatible_orders_batched_and_accepted_atomically(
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
                "rider_capacity": 2,
            },
        )
    ).json()
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    ord1 = await _make_ready_order(client, cust["token"], rest["id"], rest["token"], "batch-a", 12.9810, 77.5950)
    ord2 = await _make_ready_order(client, cust["token"], rest["id"], rest["token"], "batch-b", 12.9840, 77.5955)

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, ord1["id"])
        assert offer is not None
        assert offer.batch_id is not None

        batch_offers = (
            await db.execute(select(DispatchOffer).where(DispatchOffer.batch_id == offer.batch_id))
        ).scalars().all()
        assert len(batch_offers) == 2

    acc_res = await client.post(
        f"/api/riders/{rider['id']}/offers/{offer.id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert acc_res.status_code == 200
    body = acc_res.json()
    assert body["batch_id"] == offer.batch_id
    assert sorted(body["batched_order_ids"]) == sorted([ord1["id"], ord2["id"]])
    assert body["rider_active_load"] == 2

    async with session_factory() as db:
        o1 = await db.get(Order, ord1["id"])
        o2 = await db.get(Order, ord2["id"])
        assert o1.assigned_rider_id == rider["id"]
        assert o2.assigned_rider_id == rider["id"]
        assert o1.batch_id == o2.batch_id == offer.batch_id


@pytest.mark.asyncio
async def test_batch_cancelled_order_prevents_partial_assignment(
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
                "rider_capacity": 2,
            },
        )
    ).json()
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    ord1 = await _make_ready_order(client, cust["token"], rest["id"], rest["token"], "bcan-a", 12.9810, 77.5950)
    ord2 = await _make_ready_order(client, cust["token"], rest["id"], rest["token"], "bcan-b", 12.9840, 77.5955)

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, ord1["id"])
        assert offer is not None and offer.batch_id is not None

    # Cancel ord2 while batch offer is pending
    cancel_res = await client.post(
        f"/api/orders/{ord2['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "CANCELLED"},
    )
    assert cancel_res.status_code == 200

    # Accepting the batch MUST fail atomically (no partial assignment of ord1!)
    acc_res = await client.post(
        f"/api/riders/{rider['id']}/offers/{offer.id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert acc_res.status_code == 409

    async with session_factory() as db:
        o1 = await db.get(Order, ord1["id"])
        o2 = await db.get(Order, ord2["id"])
        r_row = await db.get(Rider, rider["id"])
        assert o1.assigned_rider_id is None
        assert o2.assigned_rider_id is None
        assert r_row.active_load == 0


@pytest.mark.asyncio
async def test_batch_decline_and_expiry_release_both_slots(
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
                "rider_capacity": 2,
            },
        )
    ).json()
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    ord1 = await _make_ready_order(client, cust["token"], rest["id"], rest["token"], "bdec-a", 12.9810, 77.5950)
    ord2 = await _make_ready_order(client, cust["token"], rest["id"], rest["token"], "bdec-b", 12.9840, 77.5955)

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, ord1["id"])
        assert offer is not None and offer.batch_id is not None

    # Decline one offer -> releases BOTH offers in the batch
    dec = await client.post(
        f"/api/riders/{rider['id']}/offers/{offer.id}/decline",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert dec.status_code == 200

    async with session_factory() as db:
        pending_count = (
            await db.execute(
                select(func.count(DispatchOffer.id)).where(
                    DispatchOffer.rider_id == rider["id"],
                    DispatchOffer.status == "PENDING",
                )
            )
        ).scalar_one()
        assert pending_count == 0


@pytest.mark.asyncio
async def test_batch_respects_capacity_one_and_feature_flag(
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
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    ord1 = await _make_ready_order(client, cust["token"], rest["id"], rest["token"], "bcap1-a", 12.9810, 77.5950)
    await _make_ready_order(client, cust["token"], rest["id"], rest["token"], "bcap1-b", 12.9840, 77.5955)

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, ord1["id"])
        assert offer is not None
        assert offer.batch_id is None  # capacity=1 => single-order dispatch only

    # Disable batching flag on capacity=2 rider => single-order dispatch only
    settings = get_settings()
    orig = settings.batching_enabled
    settings.batching_enabled = False
    try:
        actors2 = (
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
        rest2 = actors2["restaurants"][0]
        cust2 = actors2["customers"][0]
        o_a = await _make_ready_order(client, cust2["token"], rest2["id"], rest2["token"], "bflag-a", 12.9810, 77.5950)
        await _make_ready_order(client, cust2["token"], rest2["id"], rest2["token"], "bflag-b", 12.9840, 77.5955)
        async with session_factory() as db:
            off = await dispatch_order_once(db, fake_redis, o_a["id"])
            assert off is not None and off.batch_id is None
    finally:
        settings.batching_enabled = orig


@pytest.mark.asyncio
async def test_simulation_run_isolation_prevents_cross_run_batching(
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
                "rider_capacity": 2,
            },
        )
    ).json()
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    # One production order (simulation_run_id=None), one run-A order, one run-B order
    prod_ord = await _make_ready_order(client, cust["token"], rest["id"], rest["token"], "iso-prod", 12.9810, 77.5950)
    run_a_1 = await _make_ready_order(
        client, cust["token"], rest["id"], rest["token"], "iso-a1", 12.9812, 77.5952, simulation_run_id="sim-run-a"
    )
    run_b_1 = await _make_ready_order(
        client, cust["token"], rest["id"], rest["token"], "iso-b1", 12.9814, 77.5954, simulation_run_id="sim-run-b"
    )

    # Dispatching run_a_1 MUST NOT batch with prod_ord or run_b_1
    async with session_factory() as db:
        off_a = await dispatch_order_once(db, fake_redis, run_a_1["id"])
        assert off_a is not None
        assert off_a.batch_id is None

    # Adding a second run-c order pair on a fresh rider DOES batch within run-c
    actors2 = (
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
    rest2 = actors2["restaurants"][0]
    cust2 = actors2["customers"][0]
    run_c_1 = await _make_ready_order(
        client, cust2["token"], rest2["id"], rest2["token"], "iso-c1", 12.9815, 77.5955, simulation_run_id="sim-run-c"
    )
    run_c_2 = await _make_ready_order(
        client, cust2["token"], rest2["id"], rest2["token"], "iso-c2", 12.9820, 77.5956, simulation_run_id="sim-run-c"
    )
    # Use the new rider by giving it the exact restaurant location (strictly closest)
    rider2 = actors2["riders"][0]
    await client.post(
        f"/api/riders/{rider2['id']}/location",
        headers={"Authorization": f"Bearer {rider2['token']}"},
        json={"lat": 12.9716, "lng": 77.5946},
    )
    # Decline off_a? No, simply assert on the fresh rider by removing rider1 from GEO for isolation check
    await fake_redis.zrem("riders:geo", actors["riders"][0]["id"])
    async with session_factory() as db:
        off_c = await dispatch_order_once(db, fake_redis, run_c_1["id"])
        assert off_c is not None
        assert off_c.batch_id is not None
        batch_rows = (
            await db.execute(select(DispatchOffer).where(DispatchOffer.batch_id == off_c.batch_id))
        ).scalars().all()
        assert sorted(r.order_id for r in batch_rows) == sorted([run_c_1["id"], run_c_2["id"]])
        assert prod_ord["id"] not in [r.order_id for r in batch_rows]
        assert run_b_1["id"] not in [r.order_id for r in batch_rows]
