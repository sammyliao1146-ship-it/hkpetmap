"""Snapshot the worker's queue age, outstanding work and seat balance."""
import asyncio
import logging
from math import nan

from asyncpg import InterfaceError, PostgresError
from redis.exceptions import RedisError, ResponseError

from backend.app.platform.delivery import GROUP
from .metrics import gauge

log = logging.getLogger(__name__)

# A single statement observes reservations and capacity at one MVCC snapshot.
# Include queued work during backoff, and age it from creation, not the next retry.
_SNAPSHOT = """
    WITH inventory AS (
        SELECT event_id, count(*) AS held FROM petmap.reservations
        WHERE status IN ('pending','confirmed') GROUP BY event_id
    )
    SELECT * FROM (
        SELECT count(*) AS outbox,
            greatest(0,extract(epoch FROM now()-min(created_at)))::float8 AS outbox_age
        FROM petmap.outbox WHERE delivered_at IS NULL AND dead_at IS NULL
    ) AS o CROSS JOIN (
        SELECT count(*) AS dead FROM petmap.outbox WHERE dead_at IS NOT NULL
    ) AS d CROSS JOIN (
        SELECT count(*) AS bookings,
            greatest(0,extract(epoch FROM now()-min(created_at)))::float8 AS bookings_age
        FROM petmap.booking_requests WHERE status='queued'
    ) AS b CROSS JOIN (
        SELECT count(*) AS expiry,
            greatest(0,extract(epoch FROM now()-min(expires_at)))::float8 AS expiry_age
        FROM petmap.reservations WHERE status='pending' AND expires_at<=now()
    ) AS x CROSS JOIN (
        SELECT count(*) AS mismatches FROM petmap.events e
        LEFT JOIN inventory i ON e.id=i.event_id
        WHERE e.capacity <> e.remaining + coalesce(i.held,0)
    ) AS audit
"""


async def _database(bookings):
    row = None
    busy = idle = nan
    try:
        async with asyncio.timeout(3):
            pool = await bookings.db.get()
            # Measure before the sampler itself borrows a connection.
            idle = pool.get_idle_size()
            busy = pool.get_size() - idle
            row = await pool.fetchrow(_SNAPSHOT)
    except (PostgresError, InterfaceError, OSError) as exc:
        log.warning('Worker database metrics unavailable (%s)', type(exc).__name__)

    gauge('db_connections', busy, state='busy')
    gauge('db_connections', idle, state='idle')
    for queue in ('outbox', 'bookings', 'expiry', 'dead'):
        gauge('queue_depth', row[queue] if row else nan, queue=queue)
        if queue != 'dead':
            gauge('queue_oldest_seconds', row[queue + '_age'] if row else nan, queue=queue)
    gauge('inventory_mismatch', row['mismatches'] if row else nan)


async def _pending(delivery):
    # PEL entries have been read but not acknowledged. Never infer this
    # count from XLEN (also unread), or infer zero during a broker outage.
    if delivery.redis is None:
        return nan
    try:
        async with asyncio.timeout(1):
            summary = await delivery.redis.xpending(delivery.stream, GROUP)
        return summary['pending']
    except (RedisError, OSError) as exc:
        if isinstance(exc, ResponseError) and 'NOGROUP' in str(exc):
            return 0
        log.warning('Worker Redis metrics unavailable (%s)', type(exc).__name__)
        return nan


async def sample(bookings, delivery):
    await _database(bookings)
    gauge('queue_depth', await _pending(delivery), queue='stream_pending')
