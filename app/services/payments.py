from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import hmac
import json
import time

from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.models import Order, OrderEvent, PaymentEvent
from app.redis_client import order_track_channel
from app.schemas import PaymentWebhookPayload, PaymentWebhookResponse
from app.services.outbox import enqueue_outbox_event
from app.state_machine import PaymentStatus


def parse_signature_header(header_value: str | None) -> tuple[int, list[str]]:
    """Parse X-Signature header of shape: t=<unix_seconds>,v1=<hex_digest>."""
    if not header_value:
        raise AppError(status_code=401, code="MISSING_SIGNATURE", message="Missing X-Signature header")

    timestamp: int | None = None
    signatures: list[str] = []

    for part in header_value.split(","):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "t":
            try:
                timestamp = int(v)
            except ValueError as exc:
                raise AppError(status_code=401, code="INVALID_SIGNATURE", message="Invalid signature timestamp") from exc
        elif k == "v1" and v:
            signatures.append(v.lower())

    if timestamp is None or not signatures:
        raise AppError(
            status_code=401,
            code="INVALID_SIGNATURE",
            message="X-Signature must contain t=<unix seconds> and v1=<hex hmac>",
        )
    return timestamp, signatures


def compute_webhook_signature(secret: str, timestamp: int, raw_body: bytes) -> str:
    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    return hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str | None = None,
    tolerance_seconds: int | None = None,
    now_ts: int | None = None,
) -> int:
    settings = get_settings()
    webhook_secret = secret if secret is not None else settings.payment_webhook_secret
    tolerance = tolerance_seconds if tolerance_seconds is not None else settings.payment_webhook_tolerance_seconds
    current_ts = int(now_ts if now_ts is not None else time.time())

    timestamp, provided_sigs = parse_signature_header(signature_header)

    if abs(current_ts - timestamp) > tolerance:
        raise AppError(
            status_code=401,
            code="SIGNATURE_EXPIRED",
            message="Webhook signature timestamp is outside the allowed tolerance window",
            details={"tolerance_seconds": tolerance},
        )

    expected = compute_webhook_signature(webhook_secret, timestamp, raw_body)
    if not any(hmac.compare_digest(expected, sig) for sig in provided_sigs):
        raise AppError(status_code=401, code="INVALID_SIGNATURE", message="Webhook signature verification failed")

    return timestamp


async def process_payment_webhook(
    db: AsyncSession,
    redis: Redis,
    raw_body: bytes,
    signature_header: str | None,
) -> PaymentWebhookResponse:
    # 1. Verify HMAC signature against EXACT raw bytes BEFORE parsing JSON.
    sig_timestamp = verify_webhook_signature(raw_body=raw_body, signature_header=signature_header)

    # 2. Parse and validate JSON payload.
    try:
        parsed_json = json.loads(raw_body.decode("utf-8"))
        payload = PaymentWebhookPayload.model_validate(parsed_json)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError(status_code=400, code="INVALID_JSON", message="Invalid JSON body") from exc
    except ValidationError as exc:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Webhook payload validation failed",
            details={"errors": exc.errors()},
        ) from exc

    # 3. Idempotency check on event_id.
    existing = await db.execute(select(PaymentEvent).where(PaymentEvent.event_id == payload.id))
    existing_event = existing.scalar_one_or_none()
    if existing_event is not None:
        order = await db.get(Order, payload.data.order_id)
        return PaymentWebhookResponse(
            status="ignored_duplicate",
            event_id=payload.id,
            order_id=payload.data.order_id,
            payment_status=order.payment_status if order else "UNKNOWN",
            duplicate=True,
        )

    # 4. Lock target order and update payment_status + record event atomically.
    order_res = await db.execute(select(Order).where(Order.id == payload.data.order_id).with_for_update())
    order = order_res.scalar_one_or_none()
    if order is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Order referenced in payment webhook not found")

    received_amount_dec: Decimal | None = None
    if payload.type == "payment.succeeded":
        if payload.data.amount is None:
            raise AppError(
                status_code=400,
                code="MISSING_AMOUNT",
                message="payment.succeeded webhook must include a valid amount",
            )
        try:
            received_amount_dec = Decimal(str(payload.data.amount)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        except (InvalidOperation, ValueError) as exc:
            raise AppError(
                status_code=400,
                code="INVALID_AMOUNT",
                message="Payment amount is invalid",
            ) from exc

        if received_amount_dec <= Decimal("0.00"):
            raise AppError(
                status_code=400,
                code="INVALID_AMOUNT",
                message="Payment amount must be greater than zero",
            )

        expected_total = Decimal(str(order.total)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if received_amount_dec != expected_total:
            raise AppError(
                status_code=400,
                code="AMOUNT_MISMATCH",
                message="Payment amount does not match order total",
                details={"expected": str(expected_total), "received": str(received_amount_dec)},
            )
        order.payment_status = PaymentStatus.SUCCEEDED.value
        order.paid_at = datetime.now(timezone.utc)
        event_name = "PAYMENT_SUCCEEDED"
    elif payload.type == "payment.failed":
        if payload.data.amount is not None:
            received_amount_dec = Decimal(str(payload.data.amount)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        if order.payment_status != PaymentStatus.SUCCEEDED.value:
            order.payment_status = PaymentStatus.FAILED.value
        event_name = "PAYMENT_FAILED"
    else:
        event_name = f"PAYMENT_EVENT_{payload.type.upper()}"

    payment_event = PaymentEvent(
        event_id=payload.id,
        order_id=order.id,
        event_type=payload.type,
        amount=received_amount_dec,
        payload=parsed_json,
        signature_timestamp=sig_timestamp,
    )
    db.add(payment_event)
    db.add(
        OrderEvent(
            order_id=order.id,
            event_type=event_name,
            from_status=order.status,
            to_status=order.status,
            actor_id=None,
            actor_role="payment_webhook",
            details={
                "event_id": payload.id,
                "amount": str(received_amount_dec) if received_amount_dec is not None else None,
                "type": payload.type,
            },
        )
    )
    outbox_payload = {
        "order_id": order.id,
        "payment_status": order.payment_status,
        "status": order.status,
        "event_id": payload.id,
    }
    enqueue_outbox_event(
        db,
        event_type="payment_update",
        target_kind="pubsub",
        target_name=order_track_channel(order.id),
        order_id=order.id,
        payload=outbox_payload,
    )

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        await db.refresh(order)
        return PaymentWebhookResponse(
            status="ignored_duplicate",
            event_id=payload.id,
            order_id=order.id,
            payment_status=order.payment_status,
            duplicate=True,
        )

    return PaymentWebhookResponse(
        status="processed",
        event_id=payload.id,
        order_id=order.id,
        payment_status=order.payment_status,
        duplicate=False,
    )
