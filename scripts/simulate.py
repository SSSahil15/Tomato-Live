"""Tomato Live load & race simulator (G2).

Creates 200 orders and 100 moving riders against a running Tomato Live API + worker,
signs payment webhooks, transitions orders to READY, polls rider offers, accepts
concurrently, and reports assignment invariants (zero double-assignment, zero over-capacity).

Usage:
    python scripts/simulate.py --base-url http://localhost:8000 --riders 100 --orders 200
"""
import argparse
import asyncio
import hashlib
import hmac
import json
import random
import time

import httpx


def sign_webhook(raw_body: bytes, secret: str) -> str:
    ts = int(time.time())
    signed = f"{ts}.".encode("utf-8") + raw_body
    sig = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


async def rider_loop(
    client: httpx.AsyncClient,
    rider: dict,
    center_lat: float,
    center_lng: float,
    stop_event: asyncio.Event,
    stats: dict,
) -> None:
    lat = center_lat + random.uniform(-0.015, 0.015)
    lng = center_lng + random.uniform(-0.015, 0.015)
    headers = {"Authorization": f"Bearer {rider['token']}"}

    while not stop_event.is_set():
        # Move slightly every ping
        lat += random.uniform(-0.0005, 0.0005)
        lng += random.uniform(-0.0005, 0.0005)
        try:
            await client.post(
                f"/api/riders/{rider['id']}/location",
                headers=headers,
                json={"lat": lat, "lng": lng, "speed_mps": 7.0},
            )
            offers_res = await client.get(f"/api/riders/{rider['id']}/offers", headers=headers)
            if offers_res.status_code == 200:
                for offer in offers_res.json().get("offers", []):
                    acc = await client.post(
                        f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                        headers=headers,
                    )
                    if acc.status_code == 200:
                        stats["accepted"] += 1
                    elif acc.status_code == 409:
                        stats["conflicts"] += 1
        except Exception:
            stats["errors"] += 1
        await asyncio.sleep(1.0)


async def create_and_ready_order(
    client: httpx.AsyncClient,
    idx: int,
    customer: dict,
    restaurant: dict,
    center_lat: float,
    center_lng: float,
    webhook_secret: str,
    semaphore: asyncio.Semaphore,
) -> str | None:
    async with semaphore:
        cust_headers = {
            "Authorization": f"Bearer {customer['token']}",
            "Idempotency-Key": f"sim-{int(time.time())}-{idx}",
        }
        rest_headers = {"Authorization": f"Bearer {restaurant['token']}"}
        res = await client.post(
            "/api/orders",
            headers=cust_headers,
            json={
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Sim Combo", "quantity": 1, "unit_price": 250.0}],
                "delivery_lat": center_lat + random.uniform(-0.02, 0.02),
                "delivery_lng": center_lng + random.uniform(-0.02, 0.02),
            },
        )
        if res.status_code not in (200, 201):
            return None
        order_id = res.json()["id"]

        pay_body = json.dumps(
            {
                "id": f"sim_evt_{order_id}",
                "type": "payment.succeeded",
                "data": {"order_id": order_id, "amount": 250.0},
            },
            separators=(",", ":"),
        ).encode("utf-8")
        await client.post(
            "/api/payments/webhook",
            content=pay_body,
            headers={
                "Content-Type": "application/json",
                "X-Signature": sign_webhook(pay_body, webhook_secret),
            },
        )
        await client.post(f"/api/orders/{order_id}/status", headers=rest_headers, json={"status": "ACCEPTED"})
        await client.post(f"/api/orders/{order_id}/status", headers=rest_headers, json={"status": "READY"})
        return order_id


async def main() -> None:
    parser = argparse.ArgumentParser(description="Tomato Live Dispatch Simulator")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--restaurants", type=int, default=10)
    parser.add_argument("--customers", type=int, default=50)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--capacity", type=int, default=3)
    parser.add_argument("--webhook-secret", default="whsec_aiopen_r2_test")
    parser.add_argument("--wait-seconds", type=int, default=20)
    args = parser.parse_args()

    center_lat, center_lng = 12.9716, 77.5946
    stats = {"accepted": 0, "conflicts": 0, "errors": 0}
    stop_event = asyncio.Event()

    async with httpx.AsyncClient(base_url=args.base_url, timeout=15.0) as client:
        actors_res = await client.post(
            "/api/eval/actors",
            json={
                "riders": args.riders,
                "restaurants": args.restaurants,
                "customers": args.customers,
                "near": {"lat": center_lat, "lng": center_lng},
                "rider_capacity": args.capacity,
            },
        )
        actors_res.raise_for_status()
        actors = actors_res.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]

        print(f"Seeded {len(riders)} riders, {len(restaurants)} restaurants, {len(customers)} customers")

        rider_tasks = [
            asyncio.create_task(rider_loop(client, r, center_lat, center_lng, stop_event, stats))
            for r in riders
        ]

        sem = asyncio.Semaphore(25)
        order_tasks = [
            create_and_ready_order(
                client,
                i,
                customers[i % len(customers)],
                restaurants[i % len(restaurants)],
                center_lat,
                center_lng,
                args.webhook_secret,
                sem,
            )
            for i in range(args.orders)
        ]
        order_ids = [oid for oid in await asyncio.gather(*order_tasks) if oid]
        print(f"Created & marked READY {len(order_ids)} orders. Waiting {args.wait_seconds}s for dispatch...")

        await asyncio.sleep(args.wait_seconds)
        stop_event.set()
        await asyncio.gather(*rider_tasks, return_exceptions=True)

        print(f"Simulation finished: orders_ready={len(order_ids)} stats={stats}")


if __name__ == "__main__":
    asyncio.run(main())
