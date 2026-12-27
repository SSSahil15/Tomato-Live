"""Tomato Live load & race simulator (G2).

Creates orders and moving riders against a running Tomato Live API + worker,
signs payment webhooks, transitions orders to READY, keeps rider location pings
active until dispatch verification completes, polls/accepts offers concurrently,
and verifies real assignment state via GET /api/orders/{id}.

Usage:
    python scripts/simulate.py --base-url http://localhost:8000 --riders 100 --orders 200
"""
import argparse
import asyncio
from collections import Counter
import hashlib
import hmac
import json
import random
import sys
import time

import httpx


def sign_webhook(raw_body: bytes, secret: str) -> str:
    ts = int(time.time())
    signed = f"{ts}.".encode("utf-8") + raw_body
    sig = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def _extract_error_code(response: httpx.Response) -> str:
    try:
        body = response.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict) and err.get("code"):
                return str(err["code"])
            if body.get("detail"):
                return str(body["detail"])
    except Exception:
        pass
    return f"HTTP_{response.status_code}"


async def rider_loop(
    client: httpx.AsyncClient,
    rider: dict,
    center_lat: float,
    center_lng: float,
    stop_event: asyncio.Event,
    stats: dict,
    ping_interval: float = 2.0,
) -> None:
    lat = center_lat + random.uniform(-0.015, 0.015)
    lng = center_lng + random.uniform(-0.015, 0.015)
    headers = {"Authorization": f"Bearer {rider['token']}"}
    rider_capacity = rider.get("capacity", 0)

    # Stagger initial start slightly to avoid synchronized burst spikes
    await asyncio.sleep(random.uniform(0.0, 0.5))

    while not stop_event.is_set():
        lat += random.uniform(-0.0004, 0.0004)
        lng += random.uniform(-0.0004, 0.0004)
        try:
            loc_res = await client.post(
                f"/api/riders/{rider['id']}/location",
                headers=headers,
                json={"lat": lat, "lng": lng, "speed_mps": 7.0},
            )
            if loc_res.status_code == 200:
                stats["location_pings"] += 1
            else:
                stats["location_errors"] += 1

            offers_res = await client.get(f"/api/riders/{rider['id']}/offers", headers=headers)
            if offers_res.status_code == 200:
                offers = offers_res.json().get("offers", [])
                if len(offers) > stats["max_pending_offers_seen"]:
                    stats["max_pending_offers_seen"] = len(offers)
                if rider_capacity and len(offers) > rider_capacity:
                    stats["pending_offer_over_capacity"] += 1

                for offer in offers:
                    acc = await client.post(
                        f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                        headers=headers,
                    )
                    if acc.status_code == 200:
                        stats["accepted_requests"] += 1
                    elif acc.status_code == 409:
                        code = _extract_error_code(acc)
                        stats["conflicts_409"][code] += 1
                    else:
                        stats["http_errors"][f"accept_{acc.status_code}"] += 1
            else:
                stats["http_errors"][f"offers_{offers_res.status_code}"] += 1
        except Exception as exc:
            stats["exceptions"][type(exc).__name__] += 1

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=ping_interval)
        except asyncio.TimeoutError:
            continue


async def create_and_ready_order(
    client: httpx.AsyncClient,
    idx: int,
    customer: dict,
    restaurant: dict,
    center_lat: float,
    center_lng: float,
    webhook_secret: str,
    semaphore: asyncio.Semaphore,
    stats: dict,
) -> tuple[str, str] | None:
    async with semaphore:
        cust_headers = {
            "Authorization": f"Bearer {customer['token']}",
            "Idempotency-Key": f"sim-{int(time.time() * 1000)}-{idx}",
        }
        rest_headers = {"Authorization": f"Bearer {restaurant['token']}"}
        try:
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
                stats["http_errors"][f"create_{res.status_code}"] += 1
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
            pay_res = await client.post(
                "/api/payments/webhook",
                content=pay_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Signature": sign_webhook(pay_body, webhook_secret),
                },
            )
            if pay_res.status_code != 200:
                stats["http_errors"][f"webhook_{pay_res.status_code}"] += 1
                return None

            acc_res = await client.post(
                f"/api/orders/{order_id}/status",
                headers=rest_headers,
                json={"status": "ACCEPTED"},
            )
            if acc_res.status_code != 200:
                stats["http_errors"][f"status_accepted_{acc_res.status_code}"] += 1
                return None

            ready_res = await client.post(
                f"/api/orders/{order_id}/status",
                headers=rest_headers,
                json={"status": "READY"},
            )
            if ready_res.status_code != 200:
                stats["http_errors"][f"status_ready_{ready_res.status_code}"] += 1
                return None

            return order_id, customer["token"]
        except Exception as exc:
            stats["exceptions"][type(exc).__name__] += 1
            return None


async def verify_orders_state(
    client: httpx.AsyncClient,
    order_refs: list[tuple[str, str]],
    rider_capacities: dict[str, int],
    semaphore: asyncio.Semaphore,
) -> dict:
    async def fetch_one(order_id: str, token: str) -> dict | None:
        async with semaphore:
            res = await client.get(
                f"/api/orders/{order_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
            if res.status_code == 200:
                return res.json()
            return None

    results = await asyncio.gather(*(fetch_one(oid, tok) for oid, tok in order_refs))
    assigned = 0
    unassigned = 0
    fetch_failed = 0
    rider_loads: Counter[str] = Counter()
    seen_order_ids: set[str] = set()
    over_capacity_riders: dict[str, dict[str, int]] = {}

    for data in results:
        if data is None:
            fetch_failed += 1
            continue
        oid = data["id"]
        seen_order_ids.add(oid)
        rid = data.get("assigned_rider_id")
        if rid:
            assigned += 1
            rider_loads[rid] += 1
        else:
            unassigned += 1

    for rid, load in rider_loads.items():
        cap = rider_capacities.get(rid, 0)
        if cap and load > cap:
            over_capacity_riders[rid] = {"load": load, "capacity": cap}

    return {
        "verified_orders": len(seen_order_ids),
        "fetch_failed": fetch_failed,
        "assigned_orders": assigned,
        "unassigned_orders": unassigned,
        "unique_riders_assigned": len(rider_loads),
        "max_orders_per_rider": max(rider_loads.values(), default=0),
        "over_capacity_riders": over_capacity_riders,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description="Tomato Live Dispatch Simulator")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--restaurants", type=int, default=10)
    parser.add_argument("--customers", type=int, default=50)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--capacity", type=int, default=3)
    parser.add_argument("--webhook-secret", default="whsec_aiopen_r2_test")
    parser.add_argument("--wait-seconds", type=int, default=45)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--ping-interval", type=float, default=2.0)
    parser.add_argument("--concurrency", type=int, default=20)
    args = parser.parse_args()

    center_lat, center_lng = 12.9716, 77.5946
    stats = {
        "accepted_requests": 0,
        "location_pings": 0,
        "location_errors": 0,
        "max_pending_offers_seen": 0,
        "pending_offer_over_capacity": 0,
        "conflicts_409": Counter(),
        "http_errors": Counter(),
        "exceptions": Counter(),
    }
    stop_event = asyncio.Event()
    started_at = time.monotonic()

    limits = httpx.Limits(max_connections=max(50, args.riders + args.concurrency), max_keepalive_connections=50)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=20.0, limits=limits) as client:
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
        rider_capacities = {r["id"]: r["capacity"] for r in riders}

        print(
            f"Seeded {len(riders)} riders (cap={args.capacity}), "
            f"{len(restaurants)} restaurants, {len(customers)} customers"
        )

        # Start rider ping/accept loops BEFORE creating orders and keep them alive
        # until dispatch verification finishes.
        rider_tasks = [
            asyncio.create_task(
                rider_loop(
                    client,
                    r,
                    center_lat,
                    center_lng,
                    stop_event,
                    stats,
                    ping_interval=args.ping_interval,
                )
            )
            for r in riders
        ]

        sem = asyncio.Semaphore(args.concurrency)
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
                stats,
            )
            for i in range(args.orders)
        ]
        order_refs = [ref for ref in await asyncio.gather(*order_tasks) if ref is not None]
        print(f"Created & marked READY {len(order_refs)}/{args.orders} orders. Monitoring assignment...")

        deadline = time.monotonic() + args.wait_seconds
        verification = {}
        while True:
            verification = await verify_orders_state(client, order_refs, rider_capacities, sem)
            if verification["unassigned_orders"] == 0 and verification["fetch_failed"] == 0:
                print("All orders assigned!")
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(args.poll_interval, remaining))

        # Final verification pass while riders are still online & pinging
        verification = await verify_orders_state(client, order_refs, rider_capacities, sem)

        # Only stop rider pings AFTER dispatch verification has completed
        stop_event.set()
        await asyncio.gather(*rider_tasks, return_exceptions=True)

    elapsed = round(time.monotonic() - started_at, 2)
    report = {
        "elapsed_seconds": elapsed,
        "orders_requested": args.orders,
        "orders_ready": len(order_refs),
        "verification": verification,
        "accepted_requests": stats["accepted_requests"],
        "conflicts_409": dict(stats["conflicts_409"]),
        "http_errors": dict(stats["http_errors"]),
        "exceptions": dict(stats["exceptions"]),
        "location_pings": stats["location_pings"],
        "location_errors": stats["location_errors"],
        "max_pending_offers_seen": stats["max_pending_offers_seen"],
        "pending_offer_over_capacity": stats["pending_offer_over_capacity"],
    }
    print(json.dumps(report, indent=2))

    if verification["over_capacity_riders"]:
        print("FAIL: Detected rider(s) exceeding capacity!", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
