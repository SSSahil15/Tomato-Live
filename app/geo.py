import math
from typing import Tuple


EARTH_RADIUS_KM = 6371.0088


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
