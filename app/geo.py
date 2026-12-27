from dataclasses import dataclass
import math
from typing import Tuple


EARTH_RADIUS_KM = 6371.0088


@dataclass(frozen=True)
class BatchRouteEvaluation:
    compatible: bool
    pickup_distance_km: float
    best_route: str
    batched_distance_km: float
    solo_a_km: float
    solo_b_km: float
    detour_a_km: float
    detour_b_km: float
    total_detour_km: float
    stops: list[dict]


def evaluate_two_order_batch(
    a_pickup: Tuple[float, float],
    a_dropoff: Tuple[float, float],
    b_pickup: Tuple[float, float],
    b_dropoff: Tuple[float, float],
    max_pickup_distance_km: float = 1.0,
    max_delivery_detour_km: float = 1.5,
    order_a_id: str | None = None,
    order_b_id: str | None = None,
) -> BatchRouteEvaluation:
    """Evaluate genuine two-order route compatibility across all feasible pickup/dropoff sequences.

    Note: Uses straight-line great-circle (Haversine) distance as a fast routing heuristic,
    NOT turn-by-turn road network distance.

    Evaluates all 4 valid pickup-before-dropoff sequences:
    - A_pickup -> B_pickup -> A_dropoff -> B_dropoff
    - A_pickup -> B_pickup -> B_dropoff -> A_dropoff
    - B_pickup -> A_pickup -> A_dropoff -> B_dropoff
    - B_pickup -> A_pickup -> B_dropoff -> A_dropoff

    Computes per-order detour compared to direct solo routes (pickup -> dropoff).
    Compatible only when pickup proximity and max per-order detour are within limits.
    """
    a_id = order_a_id or "A"
    b_id = order_b_id or "B"

    pickup_dist = haversine_km(a_pickup[0], a_pickup[1], b_pickup[0], b_pickup[1])
    solo_a = haversine_km(a_pickup[0], a_pickup[1], a_dropoff[0], a_dropoff[1])
    solo_b = haversine_km(b_pickup[0], b_pickup[1], b_dropoff[0], b_dropoff[1])
    ab_drop = haversine_km(a_dropoff[0], a_dropoff[1], b_dropoff[0], b_dropoff[1])
    b_pick_to_a_drop = haversine_km(b_pickup[0], b_pickup[1], a_dropoff[0], a_dropoff[1])
    a_pick_to_b_drop = haversine_km(a_pickup[0], a_pickup[1], b_dropoff[0], b_dropoff[1])

    def _stop(seq: int, oid: str, stop_type: str, coords: Tuple[float, float]) -> dict:
        return {"seq": seq, "order_id": oid, "type": stop_type, "lat": coords[0], "lng": coords[1]}

    routes = [
        (
            "A_pick->B_pick->A_drop->B_drop",
            pickup_dist + b_pick_to_a_drop + ab_drop,
            pickup_dist + b_pick_to_a_drop,
            b_pick_to_a_drop + ab_drop,
            [
                _stop(1, a_id, "pickup", a_pickup),
                _stop(2, b_id, "pickup", b_pickup),
                _stop(3, a_id, "dropoff", a_dropoff),
                _stop(4, b_id, "dropoff", b_dropoff),
            ],
        ),
        (
            "A_pick->B_pick->B_drop->A_drop",
            pickup_dist + solo_b + ab_drop,
            pickup_dist + solo_b + ab_drop,
            solo_b,
            [
                _stop(1, a_id, "pickup", a_pickup),
                _stop(2, b_id, "pickup", b_pickup),
                _stop(3, b_id, "dropoff", b_dropoff),
                _stop(4, a_id, "dropoff", a_dropoff),
            ],
        ),
        (
            "B_pick->A_pick->A_drop->B_drop",
            pickup_dist + solo_a + ab_drop,
            solo_a,
            pickup_dist + solo_a + ab_drop,
            [
                _stop(1, b_id, "pickup", b_pickup),
                _stop(2, a_id, "pickup", a_pickup),
                _stop(3, a_id, "dropoff", a_dropoff),
                _stop(4, b_id, "dropoff", b_dropoff),
            ],
        ),
        (
            "B_pick->A_pick->B_drop->A_drop",
            pickup_dist + a_pick_to_b_drop + ab_drop,
            a_pick_to_b_drop + ab_drop,
            pickup_dist + a_pick_to_b_drop,
            [
                _stop(1, b_id, "pickup", b_pickup),
                _stop(2, a_id, "pickup", a_pickup),
                _stop(3, b_id, "dropoff", b_dropoff),
                _stop(4, a_id, "dropoff", a_dropoff),
            ],
        ),
    ]

    best_name, best_total, dist_a, dist_b, best_stops = min(routes, key=lambda r: r[1])
    detour_a = max(0.0, dist_a - solo_a)
    detour_b = max(0.0, dist_b - solo_b)
    total_detour = best_total - (solo_a + solo_b)

    compatible = (
        pickup_dist <= max_pickup_distance_km
        and max(detour_a, detour_b) <= max_delivery_detour_km
    )

    return BatchRouteEvaluation(
        compatible=compatible,
        pickup_distance_km=round(pickup_dist, 3),
        best_route=best_name,
        batched_distance_km=round(best_total, 3),
        solo_a_km=round(solo_a, 3),
        solo_b_km=round(solo_b, 3),
        detour_a_km=round(detour_a, 3),
        detour_b_km=round(detour_b, 3),
        total_detour_km=round(total_detour, 3),
        stops=best_stops,
    )


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compute great-circle distance in kilometers between two WGS84 points."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)

    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return EARTH_RADIUS_KM * c


def estimate_eta_seconds(
    distance_km: float,
    speed_kmh: float = 25.0,
    min_seconds: int = 60,
    extra_buffer_seconds: int = 0,
) -> int:
    """Estimate travel time in seconds from distance and assumed speed."""
    if speed_kmh <= 0:
        speed_kmh = 25.0
    travel_seconds = (max(0.0, distance_km) / speed_kmh) * 3600.0
    return max(min_seconds, int(round(travel_seconds + extra_buffer_seconds)))


def compute_order_eta_seconds(
    status: str,
    restaurant_coords: Tuple[float, float] | None,
    customer_coords: Tuple[float, float] | None,
    rider_coords: Tuple[float, float] | None,
    speed_kmh: float = 25.0,
    prep_buffer_minutes: int = 5,
) -> int | None:
    """Compute sensible ETA in seconds depending on order lifecycle status."""
    if status in ("DELIVERED", "CANCELLED"):
        return 0

    prep_seconds = max(0, prep_buffer_minutes * 60)

    if status == "PICKED_UP":
        if rider_coords and customer_coords:
            dist = haversine_km(rider_coords[0], rider_coords[1], customer_coords[0], customer_coords[1])
            return estimate_eta_seconds(dist, speed_kmh=speed_kmh, min_seconds=30)
        if restaurant_coords and customer_coords:
            dist = haversine_km(restaurant_coords[0], restaurant_coords[1], customer_coords[0], customer_coords[1])
            return estimate_eta_seconds(dist, speed_kmh=speed_kmh, min_seconds=60)
        return None

    if status == "READY":
        if rider_coords and restaurant_coords and customer_coords:
            to_rest = haversine_km(rider_coords[0], rider_coords[1], restaurant_coords[0], restaurant_coords[1])
            to_cust = haversine_km(restaurant_coords[0], restaurant_coords[1], customer_coords[0], customer_coords[1])
            return estimate_eta_seconds(to_rest + to_cust, speed_kmh=speed_kmh, min_seconds=60, extra_buffer_seconds=60)
        if restaurant_coords and customer_coords:
            to_cust = haversine_km(restaurant_coords[0], restaurant_coords[1], customer_coords[0], customer_coords[1])
            return estimate_eta_seconds(to_cust, speed_kmh=speed_kmh, min_seconds=120, extra_buffer_seconds=180)
        return None

    if status in ("PLACED", "ACCEPTED"):
        if restaurant_coords and customer_coords:
            to_cust = haversine_km(restaurant_coords[0], restaurant_coords[1], customer_coords[0], customer_coords[1])
            return estimate_eta_seconds(
                to_cust,
                speed_kmh=speed_kmh,
                min_seconds=180,
                extra_buffer_seconds=prep_seconds,
            )
        return prep_seconds

    return None
