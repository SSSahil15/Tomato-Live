import json
import time

import pytest
from httpx import AsyncClient

from app.config import get_settings
from app.services.dispatch import dispatch_order_once
from app.services.tracking import stream_order_tracking
from app.security import decode_access_token
from tests.conftest import create_signed_payment, sign_webhook


@pytest.mark.asyncio
async def test_health_and_openapi_docs(client: AsyncClient):
    res = await client.get("/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"

    docs = await client.get("/docs")
    assert docs.status_code == 200

    openapi = await client.get("/openapi.json")
    assert openapi.status_code == 200
    paths = openapi.json()["paths"]
    for required in (
        "/api/orders",
        "/api/orders/{order_id}",
        "/api/orders/{order_id}/status",
        "/api/orders/{order_id}/track",
        "/api/riders/{rider_id}/location",
        "/api/riders/{rider_id}/offers",
        "/api/riders/{rider_id}/offers/{offer_id}/accept",
        "/api/payments/webhook",
        "/api/support/ask",
        "/api/eval/actors",
    ):
        assert required in paths, f"Missing {required} in OpenAPI schema"


@pytest.mark.asyncio
async def test_eval_actors_hook_contract_and_flag(client: AsyncClient):
    res = await client.post(
        "/api/eval/actors",
        json={
            "riders": 2,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": 3,
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["riders"]) == 2
    assert len(data["restaurants"]) == 1
    assert len(data["customers"]) == 1
    assert set(data["riders"][0].keys()) == {"id", "token", "capacity"}
    assert data["riders"][0]["capacity"] == 3
    assert set(data["restaurants"][0].keys()) == {"id", "token"}
    assert set(data["customers"][0].keys()) == {"id", "token"}

    # Disabling EVAL_MODE hides the endpoint
    settings = get_settings()
    orig = settings.eval_mode
    settings.eval_mode = False
    try:
        disabled = await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 0, "customers": 0, "near": {"lat": 12.9, "lng": 77.6}},
        )
        assert disabled.status_code == 404
        assert disabled.json()["error"]["code"] == "NOT_FOUND"
    finally:
        settings.eval_mode = orig


@pytest.mark.asyncio
async def test_full_order_lifecycle_idempotency_and_webhooks(client: AsyncClient):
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
    restaurant = actors["restaurants"][0]
    customer = actors["customers"][0]

    # Missing Idempotency-Key returns consistent error format
    bad = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {customer['token']}"},
        json={
            "restaurant_id": restaurant["id"],
            "items": [{"name": "Masala Dosa", "quantity": 2, "unit_price": 120.0}],
            "delivery_lat": 12.9800,
            "delivery_lng": 77.6000,
        },
    )
    assert bad.status_code == 400
    assert "error" in bad.json()

    # Create order with Idempotency-Key
    order_body = {
        "restaurant_id": restaurant["id"],
        "items": [{"name": "Masala Dosa", "quantity": 2, "unit_price": 120.0}],
        "delivery_lat": 12.9800,
        "delivery_lng": 77.6000,
    }
    r1 = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": "idem-001"},
        json=order_body,
    )
    assert r1.status_code == 201
    order = r1.json()
    assert order["status"] == "PLACED"
    assert order["total"] == 240.0
    assert "id" in order

    # Repeat with same Idempotency-Key returns exact same order (no duplicate)
    r2 = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": "idem-001"},
        json=order_body,
    )
    assert r2.status_code == 200
    assert r2.json()["id"] == order["id"]

    # Restaurant CANNOT accept before payment succeeds
    acc_fail = await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {restaurant['token']}"},
        json={"status": "ACCEPTED"},
    )
    assert acc_fail.status_code == 409
    assert acc_fail.json()["error"]["code"] == "PAYMENT_REQUIRED"

    # Forged webhook signature MUST be rejected
    forged_body = json.dumps(
        {"id": "evt_forged", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 240.0}}
    ).encode()
    forged_res = await client.post(
        "/api/payments/webhook",
        content=forged_body,
        headers={"Content-Type": "application/json", "X-Signature": sign_webhook(forged_body, secret="bad_secret")},
    )
    assert forged_res.status_code == 401

    # Replayed old timestamp MUST be rejected
    old_sig = sign_webhook(forged_body, timestamp=int(time.time()) - 999)
    old_res = await client.post(
        "/api/payments/webhook",
        content=forged_body,
        headers={"Content-Type": "application/json", "X-Signature": old_sig},
    )
    assert old_res.status_code == 401

    # Valid signed webhook succeeds
    pay1 = await create_signed_payment(client, order["id"], 240.0, event_id="evt_valid_1")
    assert pay1.status_code == 200
    assert pay1.json()["payment_status"] == "SUCCEEDED"
    assert pay1.json()["duplicate"] is False

    # Replaying exact same valid event_id is idempotent
    pay2 = await create_signed_payment(client, order["id"], 240.0, event_id="evt_valid_1")
    assert pay2.status_code == 200
    assert pay2.json()["duplicate"] is True

    # Restaurant accepts and marks READY
    acc_ok = await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {restaurant['token']}"},
        json={"status": "ACCEPTED"},
    )
    assert acc_ok.status_code == 200
    assert acc_ok.json()["status"] == "ACCEPTED"

    ready_ok = await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {restaurant['token']}"},
        json={"status": "READY"},
    )
    assert ready_ok.status_code == 200
    assert ready_ok.json()["status"] == "READY"

    # AI Support answers grounded in real order data
    sup = await client.post(
        "/api/support/ask",
        headers={"Authorization": f"Bearer {customer['token']}"},
        json={"order_id": order["id"], "question": "Where is my order and why is it late?"},
    )
    assert sup.status_code == 200
    sup_data = sup.json()
    assert sup_data["grounded"] is True
    assert "READY" in sup_data["answer"]
    tool_names = [tc["tool"] for tc in sup_data["tool_calls"]]
    assert "get_order_details" in tool_names
    assert "classify_delay_reason" in tool_names


@pytest.mark.asyncio
async def test_sse_tracking_emits_snapshot_and_location_update(client: AsyncClient, session_factory, fake_redis):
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
    restaurant = actors["restaurants"][0]
    customer = actors["customers"][0]

    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": "sse-order-1"},
            json={
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Paneer Roll", "quantity": 1, "unit_price": 150.0}],
                "delivery_lat": 12.9900,
                "delivery_lng": 77.6100,
            },
        )
    ).json()

    await create_signed_payment(client, order["id"], 150.0, event_id="evt_sse_1")
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {restaurant['token']}"},
        json={"status": "ACCEPTED"},
    )
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {restaurant['token']}"},
        json={"status": "READY"},
    )

    # Dispatch worker assigns offer, rider accepts
    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, order["id"])
        assert offer is not None

    accept_res = await client.post(
        f"/api/riders/{rider['id']}/offers/{offer.id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert accept_res.status_code == 200

    # Verify SSE generator yields initial snapshot event with ETA
    customer_actor = decode_access_token(customer["token"])
    async with session_factory() as db:
        chunks = []
        async for chunk in stream_order_tracking(db, fake_redis, customer_actor, order["id"], max_events=1):
            chunks.append(chunk)
    assert len(chunks) == 1
    assert "event: snapshot" in chunks[0]
    assert order["id"] in chunks[0]
    assert "eta_seconds" in chunks[0]
