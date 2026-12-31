"""Worker gauges distinguish unavailability, empty queues and pending entries."""
import asyncio
from math import isnan
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from redis.exceptions import ConnectionError as RedisConnectionError, ResponseError

from backend.app.observability import worker


def _capture(monkeypatch):
    points = {}

    def record(name, value, **labels):
        points[name, labels.get('state', labels.get('queue'))] = value

    monkeypatch.setattr(worker, 'gauge', record)
    return points


def test_redis_unavailable_preserves_database_metrics_and_does_not_forge_zero(monkeypatch):
    points = _capture(monkeypatch)
    stats = dict(outbox=7, outbox_age=61, dead=2, bookings=3, bookings_age=11,
                 expiry=4, expiry_age=13, mismatches=1)
    pool = NS(fetchrow=AsyncMock(return_value=stats), get_size=lambda: 6, get_idle_size=lambda: 2)
    bookings = NS(db=NS(get=AsyncMock(return_value=pool)))
    pending = AsyncMock(side_effect=RedisConnectionError('offline'))
    relay = NS(redis=NS(xpending=pending), stream='test')
    asyncio.run(worker.sample(bookings, relay))
    assert points['db_connections', 'busy'] == 4 and points['db_connections', 'idle'] == 2
    assert points['inventory_mismatch', None] == 1
    for name in ('outbox', 'bookings', 'expiry', 'dead'):
        assert points['queue_depth', name] == stats[name]
        if name != 'dead':
            assert points['queue_oldest_seconds', name] == stats[name + '_age']
    assert isnan(points['queue_depth', 'stream_pending'])
    pending.side_effect = ResponseError('NOGROUP no consumer group yet')
    asyncio.run(worker.sample(bookings, relay))
    assert points['queue_depth', 'stream_pending'] == 0


def test_database_timeout_does_not_hide_recovered_pending_entries(monkeypatch):
    points = _capture(monkeypatch)
    bookings = NS(db=NS(get=AsyncMock(side_effect=TimeoutError())))
    relay = NS(redis=NS(xpending=AsyncMock(return_value={'pending': 3})), stream='test')
    asyncio.run(worker.sample(bookings, relay))
    assert isnan(points['queue_depth', 'bookings'])
    assert isnan(points['inventory_mismatch', None])
    assert points['queue_depth', 'stream_pending'] == 3
