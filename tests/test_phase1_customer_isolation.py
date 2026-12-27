import asyncio
import json

from httpx import AsyncClient
import pytest
from sqlalchemy import select

from app.models import DispatchOffer, Order
from app.redis_client import publish_order_event
from app.security import Actor, create_access_token
from app.services.dispatch import dispatch_order_once
from app.services.tracking import stream_order_tracking
from tests.conftest import create_signed_payment


@pytest.mark.asyncio
async def test_batch_customer_data_isolation_across_orders_sse_and_support(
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
    cust_a = actors["customers"][0]
    cust_b = actors["customers"][1]
    admin_token = create_access_token(subject="admin-iso-id", role="admin", email="admin-iso@tomato.test")

    await client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": 12.9716, "lng": 77.5946},
    )

    # Distinct delivery coordinates so cross-order leakage is immediately detectable
    lat_a, lng_a = 12.9801, 77.6001
    lat_b, lng_b = 12.9812, 77.6012

    ord_a = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust_a['token']}", "Idempotency-Key": "iso-a-1"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Pasta", "quantity": 1, "unit_price": "200.00"}],
                "delivery_lat": lat_a,
                "delivery_lng": lng_a,
            },
        )
    ).json()
    ord_b = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust_b['token']}", "Idempotency-Key": "iso-b-1"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Pizza", "quantity": 1, "unit_price": "250.00"}],
                "delivery_lat": lat_b,
                "delivery_lng": lng_b,
            },
        )
    ).json()

    await create_signed_payment(client, ord_a["id"], 200.0, event_id="evt_iso_a")
    await create_signed_payment(client, ord_b["id"], 250.0, event_id="evt_iso_b")

    for oid in (ord_a["id"], ord_b["id"]):
        assert (
            await client.post(
                f"/api/orders/{oid}/status",
                headers={"Authorization": f"Bearer {rest['token']}"},
                json={"status": "ACCEPTED"},
            )
        ).status_code == 200
        assert (
            await client.post(
                f"/api/orders/{oid}/status",
                headers={"Authorization": f"Bearer {rest['token']}"},
                json={"status": "READY"},
            )
        ).status_code == 200

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, ord_a["id"])
        assert offer is not None and offer.batch_id is not None
        assert offer.batch_route_stops is not None and len(offer.batch_route_stops) == 4
        batch_id = offer.batch_id

    # Accept the batch offer as the assigned rider
    acc = await client.post(
        f"/api/riders/{rider['id']}/offers/{offer.id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert acc.status_code == 200

    # 1. Customer A cannot read Customer B's order directly
    forbidden = await client.get(
        f"/api/orders/{ord_b['id']}",
        headers={"Authorization": f"Bearer {cust_a['token']}"},
    )
    assert forbidden.status_code == 403

    # 2. Customer A & B order responses must NOT leak each other's order ID, coords, or batch metadata
    get_a = await client.get(f"/api/orders/{ord_a['id']}", headers={"Authorization": f"Bearer {cust_a['token']}"})
    assert get_a.status_code == 200
    body_a = get_a.json()
    raw_a = json.dumps(body_a)
    assert body_a["batch_id"] is None
    assert body_a["batch_sequence"] is None
    assert body_a["batch_route_stops"] is None
    assert ord_b["id"] not in raw_a
    assert str(lat_b) not in raw_a and str(lng_b) not in raw_a
    assert batch_id not in raw_a

    get_b = await client.get(f"/api/orders/{ord_b['id']}", headers={"Authorization": f"Bearer {cust_b['token']}"})
    assert get_b.status_code == 200
    body_b = get_b.json()
    raw_b = json.dumps(body_b)
    assert body_b["batch_id"] is None
    assert body_b["batch_sequence"] is None
    assert body_b["batch_route_stops"] is None
    assert ord_a["id"] not in raw_b
    assert str(lat_a) not in raw_b and str(lng_a) not in raw_b
    assert batch_id not in raw_b

    # 3. Restaurant owner must NOT receive batch metadata or unrelated customer coords
    get_rest_a = await client.get(f"/api/orders/{ord_a['id']}", headers={"Authorization": f"Bearer {rest['token']}"})
    assert get_rest_a.status_code == 200
    rest_body = get_rest_a.json()
    raw_rest = json.dumps(rest_body)
    assert rest_body["batch_id"] is None
    assert rest_body["batch_route_stops"] is None
    assert ord_b["id"] not in raw_rest
    assert str(lat_b) not in raw_rest and str(lng_b) not in raw_rest

    # 4. Assigned rider DOES receive full route needed for delivery
    get_rider_a = await client.get(f"/api/orders/{ord_a['id']}", headers={"Authorization": f"Bearer {rider['token']}"})
    assert get_rider_a.status_code == 200
    rider_body = get_rider_a.json()
    assert rider_body["batch_id"] == batch_id
    assert rider_body["batch_sequence"] is not None
    assert rider_body["batch_route_stops"] is not None and len(rider_body["batch_route_stops"]) == 4

    # 5. Admin retains full operational access
    get_admin_a = await client.get(f"/api/orders/{ord_a['id']}", headers={"Authorization": f"Bearer {admin_token}"})
    assert get_admin_a.status_code == 200
    admin_body = get_admin_a.json()
    assert admin_body["batch_id"] == batch_id
    assert admin_body["batch_route_stops"] is not None and len(admin_body["batch_route_stops"]) == 4

    # 6. Support AI timeline must NOT expose sibling order_id / batch_id / best_route to Customer A or Restaurant
    sup_a = await client.post(
        "/api/support/ask",
        headers={"Authorization": f"Bearer {cust_a['token']}"},
        json={"order_id": ord_a["id"], "question": "Where is my order?"},
    )
    assert sup_a.status_code == 200
    raw_sup_a = json.dumps(sup_a.json())
    assert ord_b["id"] not in raw_sup_a
    assert batch_id not in raw_sup_a
    assert "batched_order_id" not in raw_sup_a
    assert "best_route" not in raw_sup_a

    sup_admin = await client.post(
        "/api/support/ask",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"order_id": ord_a["id"], "question": "Where is my order?"},
    )
    assert sup_admin.status_code == 200
    raw_sup_admin = json.dumps(sup_admin.json())
    assert batch_id in raw_sup_admin
    assert ord_b["id"] in raw_sup_admin

    # 7. SSE initial snapshot AND live update events enforce identical privacy rules
    cust_actor = Actor(id=cust_a["id"], role="customer", email="cust-a@tomato.test")
    collected: list[str] = []

    async def consume_sse():
        async with session_factory() as db:
            async for chunk in stream_order_tracking(db, fake_redis, cust_actor, ord_a["id"], max_events=2):
                collected.append(chunk)

    consumer_task = asyncio.create_task(consume_sse())
    await asyncio.sleep(0.05)
    await publish_order_event(
        fake_redis,
        ord_a["id"],
        "rider_assigned",
        {
            "order_id": ord_a["id"],
            "status": "READY",
            "assigned_rider_id": rider["id"],
            "batch_id": batch_id,
            "batched_order_id": ord_b["id"],
            "batch_route_stops": [{"order_id": ord_b["id"], "lat": lat_b, "lng": lng_b}],
        },
    )
    await asyncio.wait_for(consumer_task, timeout=3.0)
    data_events = [c for c in collected if c.startswith("event: ")]
    assert len(data_events) == 2
    combined_sse = "".join(data_events)
    assert ord_b["id"] not in combined_sse
    assert batch_id not in combined_sse
    assert str(lat_b) not in combined_sse and str(lng_b) not in combined_sse
    assert "batch_route_stops" not in combined_sse or '"batch_route_stops": null' in combined_sse

    # Sanity check DB still stores full batch route intact for dispatch/audit
    async with session_factory() as db:
        o1 = await db.get(Order, ord_a["id"])
        assert o1 is not None and o1.batch_id == batch_id
        offers_in_batch = (
            await db.execute(select(DispatchOffer).where(DispatchOffer.batch_id == batch_id))
        ).scalars().all()
        assert len(offers_in_batch) == 2
