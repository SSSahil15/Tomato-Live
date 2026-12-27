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


_RETRY_KEY_TTL_SECONDS = 86_400
_DLQ_SEEN_TTL_SECONDS = 604_800  # 7 days dedup window
_fakeredis_dlq_lock: asyncio.Lock | None = None


def _get_fakeredis_dlq_lock() -> asyncio.Lock:
    global _fakeredis_dlq_lock
    if _fakeredis_dlq_lock is None:
        _fakeredis_dlq_lock = asyncio.Lock()
    return _fakeredis_dlq_lock


# Atomically move a poison message to the DLQ stream exactly once:
# KEYS[1] = dlq_stream
# KEYS[2] = primary_stream
# KEYS[3] = retry_key
# KEYS[4] = dlq_seen_key
# ARGV[1] = group_name
# ARGV[2] = msg_id
# ARGV[3] = dlq_seen_ttl_seconds
# ARGV[4..] = field/value pairs for DLQ XADD
# Returns: DLQ message id string if inserted, or "DUPLICATE" if already moved.
_MOVE_TO_DLQ_LUA = """
if redis.call('EXISTS', KEYS[4]) == 1 then
    redis.call('XACK', KEYS[2], ARGV[1], ARGV[2])
    redis.call('DEL', KEYS[3])
    return 'DUPLICATE'
end
local args = {'XADD', KEYS[1], 'MAXLEN', '~', '10000', '*'}
for i = 4, #ARGV do
    table.insert(args, ARGV[i])
end
local dlq_id = redis.call(unpack(args))
redis.call('XACK', KEYS[2], ARGV[1], ARGV[2])
redis.call('DEL', KEYS[3])
redis.call('SET', KEYS[4], dlq_id, 'EX', tonumber(ARGV[3]))
return dlq_id
"""


def _message_retry_key(stream_name: str, msg_id: str) -> str:
    return f"{stream_name}:retries:{msg_id}"


def _dlq_seen_key(dlq_stream: str, msg_id: str) -> str:
    return f"{dlq_stream}:seen:{msg_id}"


async def _move_to_dlq(
    redis: Redis,
    *,
    stream_name: str,
    group_name: str,
    msg_id: str,
    order_id: str | None,
    reason: str | None,
    attempts: int,
    exc: Exception,
) -> str:
    """Atomically persist a poison message to the DLQ stream exactly once, then ACK.

    Never stores raw exception strings, SQL parameters, hostnames, or payload fragments.
    """
    from redis.exceptions import ResponseError

    settings = get_settings()
    dlq_stream = settings.dispatch_dlq_stream
    retry_key = _message_retry_key(stream_name, msg_id)
    seen_key = _dlq_seen_key(dlq_stream, msg_id)

    # Safe metadata only — detailed tracebacks stay in protected server logs.
    dlq_fields = {
        "order_id": str(order_id or ""),
        "original_stream": stream_name,
        "original_msg_id": str(msg_id),
        "reason": str(reason or ""),
        "attempts": str(attempts),
        "error_type": type(exc).__name__,
        "error_code": "DISPATCH_FAILED_MAX_RETRIES",
        "dead_lettered_at": datetime.now(timezone.utc).isoformat(),
    }
    flat_fields: list[str] = []
    for k, v in dlq_fields.items():
        flat_fields.extend([k, v])

    try:
        res = await redis.eval(
            _MOVE_TO_DLQ_LUA,
            4,
            dlq_stream,
            stream_name,
            retry_key,
            seen_key,
            group_name,
            str(msg_id),
            str(_DLQ_SEEN_TTL_SECONDS),
            *flat_fields,
        )
        result_str = res.decode("utf-8") if isinstance(res, bytes) else str(res)
    except ResponseError as eval_exc:
        msg = str(eval_exc).lower()
        if "unknown command" not in msg and "lua" not in msg and "lupa" not in msg:
            raise
        # fakeredis fallback when lupa is not installed
        async with _get_fakeredis_dlq_lock():
            if await redis.exists(seen_key):
                await redis.xack(stream_name, group_name, msg_id)
                await redis.delete(retry_key)
                result_str = "DUPLICATE"
            else:
                dlq_id = await redis.xadd(dlq_stream, dlq_fields, maxlen=10_000, approximate=True)
                await redis.xack(stream_name, group_name, msg_id)
                await redis.delete(retry_key)
                await redis.set(seen_key, str(dlq_id), ex=_DLQ_SEEN_TTL_SECONDS)
                result_str = str(dlq_id)

    if result_str == "DUPLICATE":
        logger.info(
            "Skipped duplicate DLQ transition (already moved) stream=%s msg=%s order=%s",
            dlq_stream,
            msg_id,
            order_id,
        )
    else:
        logger.error(
            "Moved poison message to DLQ stream=%s dlq_id=%s msg=%s order=%s attempts=%d error_type=%s",
            dlq_stream,
            result_str,
            msg_id,
            order_id,
            attempts,
            type(exc).__name__,
        )
    return result_str


async def _process_stream_message(
    redis: Redis,
    session_factory,
    stream_name: str,
    group_name: str,
    msg_id: str,
    fields: dict,
) -> bool:
    """Process one stream message with bounded retries and durable DLQ transition.

    - ACKs immediately after successful processing.
    - On failure, increments a durable Redis retry counter (survives restarts).
    - Leaves the message pending until ``worker_max_retries`` is reached, then writes
      metadata (without sensitive payload dumps) to ``dispatch_dlq_stream`` BEFORE ACKing.
    """
    settings = get_settings()
    max_retries = max(1, settings.worker_max_retries)
    order_id = fields.get("order_id") if isinstance(fields, dict) else None
    reason = fields.get("reason") if isinstance(fields, dict) else None
    retry_key = _message_retry_key(stream_name, msg_id)

    try:
        if order_id:
            async with session_factory() as db:
                offer = await dispatch_order_once(db, redis, order_id)
                if offer:
                    logger.info("Offered order=%s to rider=%s offer=%s", order_id, offer.rider_id, offer.id)
        await redis.xack(stream_name, group_name, msg_id)
        try:
            await redis.delete(retry_key)
        except Exception:
            pass
        return True
    except Exception as exc:
        try:
            attempts = int(await redis.incr(retry_key))
            await redis.expire(retry_key, _RETRY_KEY_TTL_SECONDS)
        except Exception:
            attempts = 1

        if attempts >= max_retries:
            try:
                await _move_to_dlq(
                    redis,
                    stream_name=stream_name,
                    group_name=group_name,
                    msg_id=msg_id,
                    order_id=order_id,
                    reason=reason,
                    attempts=attempts,
                    exc=exc,
                )
            except Exception as dlq_exc:
                # Never ACK if DLQ persistence itself failed!
                logger.exception(
                    "Failed persisting poison message to DLQ msg=%s order=%s: %s",
                    msg_id,
                    order_id,
                    type(dlq_exc).__name__,
                )
        else:
            logger.warning(
                "Dispatch failed (will retry) msg=%s order=%s attempt=%d/%d error_type=%s",
                msg_id,
                order_id,
                attempts,
                max_retries,
                type(exc).__name__,
            )
        return False


async def reclaim_stale_messages(
    redis: Redis,
    session_factory,
    stream_name: str,
    group_name: str,
    consumer_name: str,
    min_idle_ms: int,
    count: int = 20,
    max_total: int = 20,
) -> int:
    """Recover a bounded batch of abandoned pending messages via XAUTOCLAIM.

    Capping each invocation at ``max_total`` prevents a large stale backlog from
    monopolizing the consumer loop; remaining messages are reclaimed on subsequent cycles.
    """
    reclaimed = 0
    cursor = "0-0"
    budget = max(1, max_total)

    while reclaimed < budget:
        batch_count = min(max(1, count), budget - reclaimed)
        result = await redis.xautoclaim(
            name=stream_name,
            groupname=group_name,
            consumername=consumer_name,
            min_idle_time=min_idle_ms,
            start_id=cursor,
            count=batch_count,
        )
        # redis-py returns (next_start_id, messages, deleted_ids)
        next_cursor = result[0]
        messages = result[1] if len(result) > 1 else []

        if not messages:
            break

        for msg_id, fields in messages:
            await _process_stream_message(redis, session_factory, stream_name, group_name, msg_id, fields)
            reclaimed += 1
            if reclaimed >= budget:
                break

        if next_cursor in ("0-0", b"0-0", None) or next_cursor == cursor:
            break
        cursor = next_cursor

    if reclaimed:
        logger.info("Reclaimed and processed %d stale pending message(s)", reclaimed)
    return reclaimed


async def run_stream_consumer(stop_event: asyncio.Event, consumer_name: str) -> None:
    """Consume dispatch stream with bounded queue backpressure and graceful drain.

    Instead of spawning an unbounded asyncio task per XREADGROUP message, messages are
    placed onto a bounded ``asyncio.Queue`` drained by a fixed pool of
    ``worker_max_concurrency`` worker coroutines. When the queue is full, the reader
    pauses fetching new messages so excess work remains safely in Redis Streams.
    """
    settings = get_settings()
    redis = get_redis()
    session_factory = get_session_factory()
    max_concurrency = max(1, settings.worker_max_concurrency)
    queue_maxsize = (
        settings.worker_queue_maxsize
        if settings.worker_queue_maxsize > 0
        else max(max_concurrency * 2, 1)
    )
    shutdown_timeout = max(1.0, settings.worker_shutdown_timeout_seconds)
    work_queue: asyncio.Queue[tuple[str, str, dict] | None] = asyncio.Queue(maxsize=queue_maxsize)

    async def _worker_loop(worker_idx: int) -> None:
        while True:
            item = await work_queue.get()
            if item is None:
                work_queue.task_done()
                return
            stream_name, msg_id, fields = item
            try:
                await _process_stream_message(
                    redis,
                    session_factory,
                    stream_name,
                    settings.dispatch_group,
                    msg_id,
                    fields,
                )
            except asyncio.CancelledError:
                logger.info("Dispatch worker slot %d cancelled mid-shutdown", worker_idx)
                raise
            finally:
                work_queue.task_done()

    await ensure_stream_group(redis, settings.dispatch_stream, settings.dispatch_group)
    logger.info(
        "Dispatch stream consumer started: stream=%s group=%s consumer=%s max_concurrency=%d queue_maxsize=%d",
        settings.dispatch_stream,
        settings.dispatch_group,
        consumer_name,
        max_concurrency,
        queue_maxsize,
    )

    worker_tasks = [
        asyncio.create_task(_worker_loop(i), name=f"dispatch-worker-{i}")
        for i in range(max_concurrency)
    ]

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
            # Explicit backpressure: wait until queue has capacity before calling XREADGROUP
            if work_queue.full():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass
                continue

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

                available_slots = max(1, queue_maxsize - work_queue.qsize())
                entries = await redis.xreadgroup(
                    groupname=settings.dispatch_group,
                    consumername=consumer_name,
                    streams={settings.dispatch_stream: ">"},
                    count=available_slots,
                    block=1000,
                )
                loop_count += 1
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("Error reading dispatch stream: %s", exc)
                await asyncio.sleep(1.0)
                continue

            if not entries:
                continue

            for stream_name, messages in entries:
                for msg_id, fields in messages:
                    while not stop_event.is_set():
                        try:
                            work_queue.put_nowait((stream_name, msg_id, fields))
                            break
                        except asyncio.QueueFull:
                            await asyncio.sleep(0.05)
                    if stop_event.is_set():
                        break
    finally:
        logger.info(
            "Gracefully shutting down dispatch consumer (queued=%d, timeout=%ss)",
            work_queue.qsize(),
            shutdown_timeout,
        )
        # Drain currently queued items up to shutdown_timeout; remaining items stay un-ACKed in Redis
        try:
            await asyncio.wait_for(work_queue.join(), timeout=shutdown_timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "Shutdown drain timed out after %ss with %d unfinished item(s); leaving un-ACKed for recovery",
                shutdown_timeout,
                work_queue.qsize(),
            )
        for task in worker_tasks:
            task.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)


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
