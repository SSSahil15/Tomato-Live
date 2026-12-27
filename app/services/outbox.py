"""Transactional outbox helper and reliable background publisher.

Business state changes and outbox rows are committed in the same PostgreSQL
transaction. If Redis is temporarily unavailable, events stay PENDING in
``outbox_events`` and are published by the worker with bounded exponential
backoff and abandoned-claim recovery.
"""
from datetime import datetime, timedelta, timezone
import json
import logging
import time
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import OutboxEvent

logger = logging.getLogger("tomato.outbox")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def enqueue_outbox_event(
    db: AsyncSession,
    *,
    event_type: str,
    target_kind: str,
    target_name: str,
    payload: dict[str, Any],
    order_id: str | None = None,
) -> OutboxEvent:
    """Stage an outbox row inside the caller's active database transaction."""
    ev = OutboxEvent(
        event_type=event_type,
        target_kind=target_kind,
        target_name=target_name,
        order_id=order_id,
        payload=payload,
        status="PENDING",
        attempts=0,
        next_retry_at=None,
    )
    db.add(ev)
    return ev


def _backoff_seconds(attempts: int) -> int:
    settings = get_settings()
    base = max(1, settings.outbox_retry_base_seconds)
    cap = max(base, settings.outbox_retry_max_seconds)
    return min(base * (2 ** max(0, min(attempts - 1, 10))), cap)


async def publish_pending_outbox_events(
    db: AsyncSession,
    redis: Redis,
    publisher_id: str = "publisher-1",
    batch_size: int | None = None,
) -> int:
    """Claim and publish pending or abandoned outbox events to Redis.

    Uses ``SELECT ... FOR UPDATE SKIP LOCKED`` so concurrent publishers never
    process the same outbox row simultaneously.
    """
    settings = get_settings()
    now = utcnow()
    limit = batch_size if batch_size is not None else settings.outbox_batch_size
    stale_claim_cutoff = now - timedelta(seconds=settings.outbox_claim_timeout_seconds)

    claim_filter = or_(
        and_(
            OutboxEvent.status == "PENDING",
            or_(OutboxEvent.next_retry_at.is_(None), OutboxEvent.next_retry_at <= now),
        ),
        and_(
            OutboxEvent.status == "PROCESSING",
            OutboxEvent.locked_at <= stale_claim_cutoff,
        ),
    )

    res = await db.execute(
        select(OutboxEvent)
        .where(claim_filter)
        .order_by(OutboxEvent.created_at.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    events = res.scalars().all()
    if not events:
        return 0

    for ev in events:
        ev.status = "PROCESSING"
        ev.locked_at = now
        ev.locked_by = publisher_id
    await db.commit()

    published = 0
    for ev in events:
        try:
            # Perform Redis I/O outside any open DB write transaction.
            if ev.target_kind == "stream":
                fields = {
                    k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v))
                    for k, v in ev.payload.items()
                }
                fields.setdefault("outbox_id", ev.id)
                fields.setdefault("enqueued_at", str(time.time()))
                await redis.xadd(ev.target_name, fields, maxlen=100_000, approximate=True)
            else:
                envelope = {
                    "event": ev.event_type,
                    "order_id": ev.order_id,
                    "outbox_id": ev.id,
                    "timestamp": time.time(),
                    "data": ev.payload,
                }
                await redis.publish(ev.target_name, json.dumps(envelope, default=str))

            ev.status = "PUBLISHED"
            ev.published_at = utcnow()
            ev.locked_at = None
            ev.locked_by = None
            ev.last_error = None
            # Commit per event so a crash mid-batch cannot re-publish already-committed events.
            await db.commit()
            published += 1
        except Exception as exc:
            ev.attempts += 1
            ev.locked_at = None
            ev.locked_by = None
            ev.last_error = str(exc)[:500]
            if ev.attempts >= settings.outbox_max_attempts:
                ev.status = "FAILED"
                logger.error("Outbox event %s exhausted retries (%d): %s", ev.id, ev.attempts, exc)
            else:
                ev.status = "PENDING"
                ev.next_retry_at = utcnow() + timedelta(seconds=_backoff_seconds(ev.attempts))
                logger.warning("Outbox event %s publish failed (attempt %d): %s", ev.id, ev.attempts, exc)
            await db.commit()

    return published
