"""Standalone async dispatch worker for Tomato Live.

Responsibilities:
1. Consume READY/retry order events from Redis Streams (consumer group).
2. Recover abandoned pending stream messages using XAUTOCLAIM.
3. Find nearest online, eligible riders via Redis GEO (excluding riders silent > 60s).
4. Create DispatchOffers with 30-second expiry and capacity reservation.
5. Periodically sweep expired offers (re-enqueueing to next rider) and offline riders.
6. Publish a periodic worker heartbeat key in Redis.
"""
import asyncio
from datetime import datetime, timezone
import logging
import signal

from redis.asyncio import Redis

from app.config import get_settings, validate_production_security
from app.db import close_engine, get_session_factory, init_engine
from app.redis_client import (
    close_redis,
    ensure_stream_group,
    get_redis,
    init_redis,
    worker_heartbeat_key,
)
from app.services.dispatch import (
    dispatch_order_once,
    retry_unassigned_ready_orders,
    sweep_expired_offers,
    sweep_offline_riders,
)
from app.services.outbox import publish_pending_outbox_events

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("tomato.worker")


async def publish_worker_heartbeat(redis: Redis, consumer_name: str, ttl_seconds: int) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    await redis.set(worker_heartbeat_key(consumer_name), now_iso, ex=max(5, ttl_seconds))


async def _process_stream_message(
    redis: Redis,
    session_factory,
    stream_name: str,
    group_name: str,
    msg_id: str,
    fields: dict,
) -> None:
    order_id = fields.get("order_id") if isinstance(fields, dict) else None
    try:
        if order_id:
            async with session_factory() as db:
                offer = await dispatch_order_once(db, redis, order_id)
                if offer:
                    logger.info("Offered order=%s to rider=%s offer=%s", order_id, offer.rider_id, offer.id)
        await redis.xack(stream_name, group_name, msg_id)
    except Exception as exc:
        logger.exception("Failed dispatching order=%s msg=%s: %s", order_id, msg_id, exc)


async def reclaim_stale_messages(
    redis: Redis,
    session_factory,
    stream_name: str,
    group_name: str,
    consumer_name: str,
    min_idle_ms: int,
    count: int = 20,
) -> int:
    """Recover and process abandoned pending messages from crashed consumers via XAUTOCLAIM."""
    reclaimed = 0
    cursor = "0-0"

    while True:
        result = await redis.xautoclaim(
            name=stream_name,
            groupname=group_name,
            consumername=consumer_name,
            min_idle_time=min_idle_ms,
            start_id=cursor,
            count=count,
        )
        # redis-py returns (next_start_id, messages, deleted_ids)
        next_cursor = result[0]
        messages = result[1] if len(result) > 1 else []

        if not messages:
            break

        for msg_id, fields in messages:
            await _process_stream_message(redis, session_factory, stream_name, group_name, msg_id, fields)
            reclaimed += 1

        if next_cursor in ("0-0", b"0-0", None) or next_cursor == cursor:
            break
        cursor = next_cursor

    if reclaimed:
        logger.info("Reclaimed and processed %d stale pending message(s)", reclaimed)
    return reclaimed


async def run_stream_consumer(stop_event: asyncio.Event, consumer_name: str) -> None:
    settings = get_settings()
    redis = get_redis()
    session_factory = get_session_factory()
    max_concurrency = max(1, settings.worker_max_concurrency)
    semaphore = asyncio.Semaphore(max_concurrency)
    in_flight: set[asyncio.Task] = set()

    async def _bounded_process(stream_name: str, msg_id: str, fields: dict) -> None:
        async with semaphore:
            await _process_stream_message(
                redis,
                session_factory,
                stream_name,
                settings.dispatch_group,
                msg_id,
                fields,
            )

    await ensure_stream_group(redis, settings.dispatch_stream, settings.dispatch_group)
    logger.info(
        "Dispatch stream consumer started: stream=%s group=%s consumer=%s max_concurrency=%d",
        settings.dispatch_stream,
        settings.dispatch_group,
        consumer_name,
        max_concurrency,
    )

    # Recover any abandoned messages left behind before this worker started
    try:
        await reclaim_stale_messages(
            redis=redis,
            session_factory=session_factory,
            stream_name=settings.dispatch_stream,
            group_name=settings.dispatch_group,
            consumer_name=consumer_name,
            min_idle_ms=settings.worker_claim_idle_ms,
        )
    except Exception as exc:
        logger.exception("Initial XAUTOCLAIM failed: %s", exc)

    loop_count = 0
    try:
        while not stop_event.is_set():
            try:
                # Periodically reclaim stale messages from crashed peer workers
                if loop_count > 0 and loop_count % 15 == 0:
                    await reclaim_stale_messages(
                        redis=redis,
                        session_factory=session_factory,
                        stream_name=settings.dispatch_stream,
                        group_name=settings.dispatch_group,
                        consumer_name=consumer_name,
                        min_idle_ms=settings.worker_claim_idle_ms,
                    )

                entries = await redis.xreadgroup(
                    groupname=settings.dispatch_group,
                    consumername=consumer_name,
                    streams={settings.dispatch_stream: ">"},
                    count=max(20, max_concurrency * 2),
                    block=1000,
                )
                loop_count += 1
            except Exception as exc:
                logger.exception("Error reading dispatch stream: %s", exc)
                await asyncio.sleep(1.0)
                continue

            if not entries:
                continue

            for stream_name, messages in entries:
                for msg_id, fields in messages:
                    task = asyncio.create_task(_bounded_process(stream_name, msg_id, fields))
                    in_flight.add(task)
                    task.add_done_callback(in_flight.discard)
    finally:
        if in_flight:
            logger.info("Draining %d in-flight dispatch task(s) before shutdown", len(in_flight))
            await asyncio.gather(*in_flight, return_exceptions=True)


async def run_sweeper(stop_event: asyncio.Event, consumer_name: str) -> None:
    settings = get_settings()
    redis = get_redis()
    session_factory = get_session_factory()
    tick = 0

    logger.info("Dispatch sweeper started (interval=%ss)", settings.worker_sweep_interval_seconds)
    while not stop_event.is_set():
        try:
            await publish_worker_heartbeat(redis, consumer_name, settings.worker_heartbeat_ttl_seconds)
            async with session_factory() as db:
                published = await publish_pending_outbox_events(db, redis, publisher_id=consumer_name)
                if published:
                    logger.debug("Published %d outbox event(s)", published)

                expired = await sweep_expired_offers(db, redis)
                if expired:
                    logger.info("Swept %d expired offer(s)", expired)

                offline = await sweep_offline_riders(db, redis)
                if offline:
                    logger.info("Marked %d silent rider(s) offline", offline)

                # Every 5 sweeps, retry unassigned READY orders whose cooldown has elapsed
                if tick % 5 == 0:
                    retried = await retry_unassigned_ready_orders(db, redis)
                    if retried:
                        logger.info("Re-enqueued %d unassigned READY order(s)", retried)
            tick += 1
        except Exception as exc:
            logger.exception("Error in dispatch sweeper: %s", exc)

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.worker_sweep_interval_seconds)
        except asyncio.TimeoutError:
            continue


async def main() -> None:
    settings = get_settings()
    logging.getLogger().setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))
    # Worker does not issue/verify JWTs or payment webhooks.
    validate_production_security(settings, require_jwt=False, require_webhook=False)
    consumer_name = settings.resolve_dispatch_consumer()

    init_engine()
    await init_redis()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info("Tomato Live async dispatch worker running (consumer=%s)", consumer_name)
    try:
        await asyncio.gather(
            run_stream_consumer(stop_event, consumer_name),
            run_sweeper(stop_event, consumer_name),
        )
    finally:
        await close_redis()
        await close_engine()
        logger.info("Tomato Live dispatch worker stopped (consumer=%s)", consumer_name)


if __name__ == "__main__":
    asyncio.run(main())
