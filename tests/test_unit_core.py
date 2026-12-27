import time

import pytest

from app.errors import AppError
from app.geo import compute_order_eta_seconds, estimate_eta_seconds, haversine_km
from app.services.payments import compute_webhook_signature, verify_webhook_signature
from app.state_machine import validate_transition


def test_haversine_and_eta():
    # Roughly 1 degree of latitude is ~111.19 km
    dist = haversine_km(12.9716, 77.5946, 12.9816, 77.5946)
    assert 1.05 < dist < 1.18

    eta = estimate_eta_seconds(distance_km=5.0, speed_kmh=25.0)
    assert eta == 720  # 5/25 * 3600 = 720s

    assert compute_order_eta_seconds("DELIVERED", (0, 0), (1, 1), (0.5, 0.5)) == 0
    assert compute_order_eta_seconds("CANCELLED", (0, 0), (1, 1), None) == 0


def test_state_machine_legal_and_illegal_transitions():
    # Cannot accept without payment
    with pytest.raises(AppError) as exc_info:
        validate_transition("PLACED", "ACCEPTED", "restaurant", "PENDING", "r1", None)
    assert exc_info.value.code == "PAYMENT_REQUIRED"

    # Can accept with succeeded payment
    validate_transition("PLACED", "ACCEPTED", "restaurant", "SUCCEEDED", "r1", None)

    # Customer cannot accept or mark READY
    with pytest.raises(AppError) as exc_info:
        validate_transition("ACCEPTED", "READY", "customer", "SUCCEEDED", "c1", None)
    assert exc_info.value.status_code == 403

    # Cannot skip READY straight from PLACED
    with pytest.raises(AppError) as exc_info:
        validate_transition("PLACED", "READY", "admin", "SUCCEEDED", "a1", None)
    assert exc_info.value.code == "INVALID_TRANSITION"

    # Only assigned rider can mark PICKED_UP / DELIVERED
    with pytest.raises(AppError) as exc_info:
        validate_transition("READY", "PICKED_UP", "rider", "SUCCEEDED", "rider-other", "rider-1")
    assert exc_info.value.status_code == 403
    validate_transition("READY", "PICKED_UP", "rider", "SUCCEEDED", "rider-1", "rider-1")
    validate_transition("PICKED_UP", "DELIVERED", "rider", "SUCCEEDED", "rider-1", "rider-1")

    # Cancellation rules
    validate_transition("PLACED", "CANCELLED", "customer", "PENDING", "c1", None)
    with pytest.raises(AppError):
        validate_transition("ACCEPTED", "CANCELLED", "customer", "SUCCEEDED", "c1", None)
    validate_transition("ACCEPTED", "CANCELLED", "restaurant", "SUCCEEDED", "r1", None)
    with pytest.raises(AppError):
        validate_transition("PICKED_UP", "CANCELLED", "admin", "SUCCEEDED", "a1", "rider-1")


def test_webhook_signature_verification():
    raw_body = b'{"id": "evt_1", "type": "payment.succeeded", "data": {"order_id": "ord_1", "amount": 250}}'
    now = int(time.time())
    sig = compute_webhook_signature("whsec_aiopen_r2_test", now, raw_body)
    header = f"t={now},v1={sig}"

    ts = verify_webhook_signature(raw_body, header, secret="whsec_aiopen_r2_test", now_ts=now)
    assert ts == now

    # Re-serialized JSON (different whitespace) MUST fail signature verification
    reserialized = b'{"id":"evt_1","type":"payment.succeeded","data":{"order_id":"ord_1","amount":250}}'
    with pytest.raises(AppError) as exc_info:
        verify_webhook_signature(reserialized, header, secret="whsec_aiopen_r2_test", now_ts=now)
    assert exc_info.value.code == "INVALID_SIGNATURE"

    # Expired timestamp MUST fail
    with pytest.raises(AppError) as exc_info:
        verify_webhook_signature(raw_body, header, secret="whsec_aiopen_r2_test", now_ts=now + 600)
    assert exc_info.value.code == "SIGNATURE_EXPIRED"

    # Wrong secret MUST fail
    with pytest.raises(AppError) as exc_info:
        verify_webhook_signature(raw_body, header, secret="wrong_secret", now_ts=now)
    assert exc_info.value.code == "INVALID_SIGNATURE"
